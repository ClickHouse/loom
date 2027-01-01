"""run.reliance lists a memory item its run's receipts name, and a key its run's row stores
in its report (`memories_used` with the versions beside them, `misled`, `likely_used`), only
while the caller is served the key by the rule of a key that names no row
(`_served_recalled`): none in a namespace where the caller's labels may hide a row, and
elsewhere a key while every row stored at it is one the caller reads.

A receipt records which revision of an item an answer carried, whoever read it, and a
report the keys its client named; a later reader may not read those rows. A hidden key
answers as one the receipts and the report never named: the items, their cut and
`truncated`, the `not_recorded` items, the flags, the statements counted on the request and
the logs are those of a run that never read it. The handler runs against the scripted
ClickHouse of `test_run_ledger`, with the label judgment faked at the store reads it makes.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.domain.assigned_source import assigned_uri
from server.memory.domain.read_receipts import CODE_CATCH_UP, DOCUMENT, MEMORY, SKILL
from server.tasks.api.models_run import RunRelianceInput
from server.tasks.domain.reliance import Reported
from server.tasks.store import runs as runs_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.test_run_ledger import (
    REMOVED,
    T0,
    _counted_judgment,
    _FakeCH,
    _items_stored,
    _none_hidden,
    _shadow_holds_no_label_set,  # noqa: F401 — autouse: the shadow's live sets, none
    env,  # noqa: F401 — the fixture `ledger` takes
)
from tests.unit.test_run_reads_statement_sql import _opened
from tests.unit.test_run_reads_statement_sql import _run_row as _ledger_row
from tests.unit.test_run_reliance import _readable, _receipt
from tests.unit.test_run_stored_keys import (
    ITEM,
    _behind,
    _may_hide,
    _reads_with_keys,
    _report_row,
)
from tests.unit.withheld_copies import SOURCE_ID, withhold


@pytest.fixture
def ledger(env: Any) -> Any:  # noqa: F811 — `test_run_ledger`'s fixture, imported above
    """`test_run_ledger`'s scripted ClickHouse, usage events and run handlers."""
    return env


V = 1_780_000_000_000_000_001
# The keys at which the caller's labels read no row; the per-item decision's key `ITEM` is
# not served either, as no live row the caller reads holds it.
HIDDEN = {"secret:used", "secret:read", "secret:misled", "secret:likely"}


def _item(key: str, second: int, kind: str = MEMORY, namespace: str = "n") -> dict[str, Any]:
    """One item of a run's receipts as the store's read answers it."""
    return {
        "namespace": namespace,
        "kind": kind,
        "item_key": key,
        "last_served": T0 + timedelta(seconds=second),
        "seen": [("", V, False)],
    }


DOC = _item("docs://guide", 3, kind=DOCUMENT)
SKILL_ITEM = _item("deploy", 4, kind=SKILL)
# A catch-up position: a judgment that cannot run leaves it listed.
CATCH_UP = _item("dir:src", 0, kind=CODE_CATCH_UP)
UNJUDGED = [CODE_CATCH_UP]


def _counted_reads(fake: _FakeCH) -> None:
    """Each statement of the scripted ClickHouse counts on the request, as the client
    counts each statement's summary, with a row for each it answers: it counts only when
    the read runs outside private work."""
    from server.core import request_work

    one, every = fake.query_one, fake.query_all

    async def query_one(sql: str, params: Any = None) -> Any:
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 10, "elapsed_ns": 100})
        return await one(sql, params)

    async def query_all(sql: str, params: Any = None) -> Any:
        rows = await every(sql, params)
        read = 1 + len(rows)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 10 * read, "elapsed_ns": 100}
        )
        return rows

    fake.query_one, fake.query_all = query_one, query_all


def _stored(fake: _FakeCH, row: dict[str, Any], *reads: list[dict[str, Any]]) -> None:
    """The run row, that receipts were kept when it started, and what each receipt read
    answers."""
    fake.one += [row, {"kept": 1}]
    fake.all += list(reads)


def _answered(
    h: Any, caplog: pytest.LogCaptureFixture, *, reasons: bool = False, **body: Any
) -> tuple[dict[str, Any], tuple[int, int, int], list[Any], list[str]]:
    """What run.reliance of `o/n` answers for `body`, the statements, rows and bytes it
    counts on its request, the records it logs and the notes its `degraded` lists, without
    their reasons unless `reasons`, the instant its coverage names held still."""
    from server.core import request_work
    from server.observability import degradations
    from server.tasks.app import run_as_served

    async def call() -> tuple[dict[str, Any], list[str]]:
        degradations.begin()
        out = await h.handle_run_reliance(RunRelianceInput(org="o", namespace="n", **body))
        return out.model_dump(), degradations.current()

    caplog.clear()
    bag = request_work.begin()
    try:
        with patch.object(run_as_served, "utc_now", return_value=T0.replace(tzinfo=UTC)):
            out, notes = asyncio.run(call())
    finally:
        request_work._current.set(None)
    logged = [(r.name, r.levelno, r.getMessage()) for r in caplog.records]
    counted = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
    return out, counted, logged, [note if reasons else note.split(" (")[0] for note in notes]


class _NoLogs:
    """A stand-in for pytest's log capture where no record is compared."""

    records: list[Any] = []

    def clear(self) -> None:
        pass


def _receipt_reads(fake: _FakeCH) -> list[dict[str, Any]]:
    """The parameters of each receipt read the handler made."""
    return [params for kind, sql, params in fake.calls if kind == "all" and "seen" in sql]


def _listed(out: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(item["namespace"], item["key"], item["state"]) for item in out["items"]]


# A run whose receipts and report name keys hidden from the caller beside readable ones, a
# per-item decision's key among the receipts; then the same run had it never read or
# reported the hidden ones. The receipts are in the order the read sorts them: the
# reported items of the run's namespace first, then last served first.
HELD_AND_NEVER = (
    (
        _report_row(
            ["ci:flaky", "secret:used"], [V, V], ["secret:misled", "ci:flaky"], ["secret:likely"]
        ),
        [
            _item("secret:used", 5),
            _item("ci:flaky", 1),
            _item(ITEM, 6),
            _item("secret:read", 4),
            DOC,
            _item("ci:other", 2),
        ],
    ),
    (
        _report_row(["ci:flaky"], [V], ["ci:flaky"], []),
        [_item("ci:flaky", 1), DOC, _item("ci:other", 2)],
    ),
)


def test_run_reliance_lists_no_receipted_or_reported_key_the_callers_labels_hide(
    ledger, monkeypatch, caplog
) -> None:
    """Fails when run.reliance lists a memory item of a key the run's receipts name at
    which the caller's labels do not read every row, or a per-item decision's key no live
    row the caller reads holds, or a key of the run's report or its flags so hidden, or
    when its answer, the statements it counts on the request or its logs differ from those
    of the run had it never read or reported the key. The receipts and the report are
    judged in one read, within run.reliance's own budget."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    made = _counted_judgment(monkeypatch, HIDDEN)
    _counted_reads(fake)
    budgets: list[str] = []
    judged_budget = h.judged_budget_ms

    def judged_budget_ms(op: str, declared: int) -> int:
        budgets.append(op)
        return judged_budget(op, declared)

    monkeypatch.setattr(h, "judged_budget_ms", judged_budget_ms)
    answers = []
    for row, items in HELD_AND_NEVER:
        _stored(fake, row, items)
        answers.append(_answered(h, caplog, run_id="r1"))
    assert answers[0] == answers[1]
    out = answers[0][0]
    assert _listed(out) == [
        ("n", "ci:flaky", "reported_and_served"),
        ("n", "docs://guide", "returned"),
        ("n", "ci:other", "returned"),
    ]
    assert [(i["misled"], i["likely_used"]) for i in out["items"]][0] == (True, False)
    # One label read a call, of every key the report and the receipts name.
    assert made.count("hidden_keys") == 2
    assert set(budgets) == {"run.reliance"}
    assert [params["memory_in"] for params in _receipt_reads(fake)] == [["n"], ["n"]]


def test_run_reliance_lists_no_memory_item_where_the_callers_labels_may_hide_a_row(
    ledger, monkeypatch, caplog
) -> None:
    """Fails when run.reliance lists a memory item or a reported key of the run's namespace
    to a caller whose labels may hide a row there, reads a row to judge one, or lets the
    receipt read take such an item, which would hold a place in its bound and its cut:
    the run answers as one that read and reported no memory there."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _may_hide(monkeypatch)
    _counted_judgment(monkeypatch, set())
    made = _reads_with_keys(monkeypatch)
    _counted_reads(fake)
    held, items = HELD_AND_NEVER[0]
    answers = []
    for row, read in ((held, items), (_report_row([], [], [], []), [DOC])):
        _stored(fake, row, read)
        answers.append(_answered(h, caplog, run_id="r1"))
    assert answers[0] == answers[1]
    assert _listed(answers[0][0]) == [("n", "docs://guide", "returned")]
    assert made == []
    assert [params["memory_in"] for params in _receipt_reads(fake)] == [[], []]


def test_run_reliance_judges_a_named_namespaces_memory_items_by_the_callers_labels_there(
    ledger, monkeypatch, caplog
) -> None:
    """Fails when run.reliance lists a memory item of another namespace the call names at
    a key the caller's labels hide there, or judges it by the run's namespace: each
    namespace's items are judged under its own scope, and a key hidden in one is listed in
    another that the caller reads."""
    from server.memory import store as memory_repo

    fake, _, h = ledger
    hidden = {("n", "secret:used"), ("team", "secret:team")}
    asked: list[tuple[str, list[str]]] = []

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> Any:
        asked.append((namespace, sorted(keys)))
        out = {k for k in keys if (namespace, k) in hidden}
        read = {k: [{"memory_key": k}] for k in keys if k not in out}
        whole = {(namespace, k): k not in out for k in keys}
        return memory_repo.HiddenKeys(out, set(keys), read, whole)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    _stored(
        fake,
        _report_row(["secret:used"], [], [], []),
        [
            _item("secret:used", 1),
            _item("secret:team", 4, namespace="team"),
            _item("secret:used", 3, namespace="team"),
            _item("ci:flaky", 2),
        ],
    )
    with _readable(h, "team"):
        out, *_ = _answered(h, caplog, run_id="r1", namespaces=["team"])
    assert _listed(out) == [("team", "secret:used", "returned"), ("n", "ci:flaky", "returned")]
    assert sorted(asked) == [
        ("n", ["ci:flaky", "secret:used"]),
        ("team", ["secret:team", "secret:used"]),
    ]
    assert _receipt_reads(fake)[0]["memory_in"] == ["n", "team"]


def _slow(monkeypatch: pytest.MonkeyPatch, h: Any) -> list[bool]:
    """The judgment's key read outlasts the op's budget, which is spent before it starts;
    each cut it takes is kept."""
    from server.memory import store as memory_repo

    cut: list[bool] = []

    async def slow(*_: Any, **__: Any) -> Any:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cut.append(True)
            raise

    monkeypatch.setattr(memory_repo, "hidden_keys", slow)
    monkeypatch.setattr(h, "judged_budget_ms", lambda *_, **__: 0)
    monkeypatch.setattr(h, "_STORED_KEYS_MIN_S", 0.05)
    return cut


def _past_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory import store as memory_repo
    from server.memory.domain.search_types import KeyRowsPastCeiling

    async def past(*_: Any, **__: Any) -> Any:
        raise KeyRowsPastCeiling("2 keys answered more than 20000 label rows")

    monkeypatch.setattr(memory_repo, "hidden_keys", past)


@pytest.mark.parametrize("case", ["behind", "past-ceiling", "slow"])
def test_run_reliance_answers_its_judged_items_unread_when_their_judgment_cannot_run(
    ledger, monkeypatch, caplog, case
) -> None:
    """Fails when run.reliance fails, or lists a memory item, a document, a skill or a
    reported key, readable ones too, while the wait for Postgres before the judgment
    fails, the judgment's key read answers more rows than its keys' ceiling, or the
    judgment runs past what is left of the op's budget; or when it answers a run whose
    keys are hidden otherwise than one with readable keys alone. They answer unread,
    `degraded` names `stored_keys_unread`, and a catch-up position is still listed.
    Behind Postgres, the receipt read takes no item of a judged kind."""
    fake, _, h = ledger
    _counted_judgment(monkeypatch, HIDDEN)
    cut: list[bool] = []
    if case == "behind":
        _behind(monkeypatch)
    elif case == "past-ceiling":
        _past_ceiling(monkeypatch)
    else:
        cut = _slow(monkeypatch, h)
    answers = []
    for row, items in HELD_AND_NEVER:
        read = [*items, SKILL_ITEM, CATCH_UP]
        _stored(fake, row, [i for i in read if case != "behind" or i["kind"] in UNJUDGED])
        answers.append(_answered(h, caplog, run_id="r1"))
    assert answers[0][0] == answers[1][0] and answers[0][3] == answers[1][3]
    out, _, _, notes = answers[0]
    assert _listed(out) == [("n", "dir:src", "returned")]
    assert notes == ["run.reliance: stored_keys_unread"]
    assert cut == ([True, True] if case == "slow" else [])
    memory_in = [] if case == "behind" else ["n"]
    assert [params["memory_in"] for params in _receipt_reads(fake)] == [memory_in] * 2
    kinds = UNJUDGED if case == "behind" else list(runs_store.RECALLED_KINDS)
    assert [params["recalled"] for params in _receipt_reads(fake)] == [kinds] * 2


@pytest.mark.parametrize("case", ["items", "keys", "may-hide"])
def test_run_reliance_judges_no_item_past_its_bound(ledger, monkeypatch, case) -> None:
    """Fails when run.reliance judges the items of a run whose receipt read answers more
    items than `STORED_KEYS_JUDGED_MAX`, or whose receipts and report name more keys than
    that: the judgment's work on the event loop, which no deadline cuts, grows with them.
    Such a run answers its memory items, documents, skills and report unread (`degraded`
    names `stored_keys_unread`) and lists its catch-up positions, read again without the
    judged kinds when the read was past its bound, so none of them depends on how many
    items of those kinds there were. A caller whose labels may hide a row is handed no
    memory item, and its documents are judged by the rule a read of one takes."""
    fake, _, h = ledger
    made = _counted_judgment(monkeypatch, set())
    monkeypatch.setattr(h, "STORED_KEYS_JUDGED_MAX", 3)
    if case == "may-hide":
        _may_hide(monkeypatch)
    if case == "keys":
        row = _report_row(["ci:a", "ci:b", "ci:c"], [], [], [])
        reads = [[_item("ci:d", 1), DOC, CATCH_UP]]
    else:
        row = _report_row([], [], [], [])
        memory = [_item(f"ci:{n}", n) for n in range(4)] if case == "items" else []
        reads = [[*memory, DOC, CATCH_UP], [CATCH_UP]]
    _stored(fake, row, *reads)
    out, _, _, notes = _answered(h, _NoLogs(), run_id="r1")
    listed = [("n", "docs://guide", "returned")] if case == "may-hide" else []
    assert _listed(out) == [*listed, ("n", "dir:src", "returned")]
    assert out["truncated"] is False
    assert made == []
    assert notes == ([] if case == "may-hide" else ["run.reliance: stored_keys_unread"])
    expected = {"items": [["n"], []], "keys": [["n"]], "may-hide": [[]]}[case]
    assert [params["memory_in"] for params in _receipt_reads(fake)] == expected
    # The read takes the items the judgment is bounded by: documents and skills are
    # judged in every namespace.
    assert _receipt_reads(fake)[0]["lim"] == 4
    if case == "items":
        assert _receipt_reads(fake)[1]["recalled"] == UNJUDGED


def test_run_reliance_cuts_its_items_after_leaving_out_the_hidden_ones(ledger, monkeypatch) -> None:
    """Fails when an item left out takes a place in the answer's cut, so the answer says it
    is cut, or lists fewer items, because of keys hidden from the caller: the read takes
    up to `STORED_KEYS_JUDGED_MAX` items, and the cut keeps `DERIVED_LIMIT` of those the
    caller is served."""
    fake, _, h = ledger
    _counted_judgment(monkeypatch, HIDDEN)
    limit = runs_store.DERIVED_LIMIT
    for extra, truncated in ((0, False), (1, True)):
        readable = [_item(f"k{n:04d}", -n) for n in range(limit + extra)]
        _stored(fake, _report_row([], [], [], []), [_item("secret:read", 1), *readable])
        out, *_ = _answered(h, _NoLogs(), run_id="r1")
        assert out["truncated"] is truncated
        assert [i["key"] for i in out["items"]] == [i["item_key"] for i in readable[:limit]]
    assert {params["lim"] for params in _receipt_reads(fake)} == {h.STORED_KEYS_JUDGED_MAX + 1}


def test_a_request_whose_receipts_under_its_keys_are_all_hidden_answers_as_one_that_holds_none(
    ledger, monkeypatch, caplog
) -> None:
    """Fails when run.reliance by request id finds a request whose only receipts, under the
    keys named and without them, are of keys hidden from the caller, or answers it
    otherwise than a request that holds no receipt: a hidden row answers as a missing
    one, in `found`, the statements and the logs."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _counted_judgment(monkeypatch, HIDDEN)
    _counted_reads(fake)

    async def label(org: str, namespace: str, request_id: str) -> Any:
        return runs_store.request_label(request_id, admin=[namespace], own_subjects=[]), False

    monkeypatch.setattr(h, "_request_label", label)
    answers = []
    for reads in (([_item("secret:read", 1)], [_item("secret:read", 1)]), ([], [])):
        fake.all += list(reads)
        answers.append(_answered(h, caplog, request_id="q1", keys=["secret:read"]))
    assert answers[0] == answers[1]
    assert answers[0][0]["found"] is False


def _removal_unheld(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller does not hold the removal entry `REMOVED` of `n`, so the label condition
    leaves out a row of `n` that carries it (`LabelScope.leaves_out`): a document whose
    newest row does, and a skill an act of which does, read as missing. Its labels may
    hide a row of `n`, so no memory item of `n` is judged."""
    scope = LabelScope(targets=("n",), unheld={"n": (REMOVED,)})
    assert scope.leaves_out("n")

    async def load(org: str, targets: Any) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


# A document and a skill whose rows carry the removal entry the caller does not hold.
SECRET = {"docs://secret", "secret-skill"}
SECRET_ITEMS = [_item("docs://secret", 6, kind=DOCUMENT), _item("secret-skill", 5, kind=SKILL)]


@pytest.mark.parametrize("beside", [True, False], ids=["beside-readable", "alone"])
def test_run_reliance_lists_no_document_or_skill_the_callers_labels_hide(
    ledger, monkeypatch, caplog, beside
) -> None:
    """Fails when run.reliance lists a document whose newest row the caller's labels leave
    out, or a skill an act of which they hide, as a read of either answers it missing, or
    when its answer, the statements it counts on the request, its logs or its notes
    differ from those of the run had it never read them. A catch-up position names a scope
    its reader asked for and no stored row, and is listed as recorded."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _removal_unheld(monkeypatch)
    made = _items_stored(monkeypatch, SECRET)
    _counted_reads(fake)
    readable = [SKILL_ITEM, DOC] if beside else []
    answers = []
    for items in ([*SECRET_ITEMS, *readable, CATCH_UP], [*readable, CATCH_UP]):
        _stored(fake, _report_row([], [], [], []), items)
        answers.append(_answered(h, caplog, run_id="r1"))
    assert answers[0] == answers[1]
    out = answers[0][0]
    listed = [("n", "deploy", "returned"), ("n", "docs://guide", "returned")] if beside else []
    assert _listed(out) == [*listed, ("n", "dir:src", "returned")]
    assert [i["kind"] for i in out["items"]] == [
        *([SKILL, DOCUMENT] if beside else []),
        CODE_CATCH_UP,
    ]
    assert out["coverage"]["complete"] is True
    # One read of each kind a call, the skills' with the erasure ledger after it, and none
    # of a kind the receipts name no item of.
    assert sorted(made) == sorted(["acts_of", "fenced", "head_reach"] * (2 if beside else 1))


def test_run_reliance_notes_no_document_it_judges(ledger, monkeypatch) -> None:
    """Fails when the judgment of a run's documents notes a labelled head the caller reads
    (`audit_label.note`), which marks the request as one that touched a labelled row, so
    its ledger row keeps no argument: a receipt names a document and the answer serves
    none of its rows, so the document is listed and noted for nothing, as a memory item
    or a skill is."""
    from server.core import request_work

    fake, _, h = ledger
    _items_stored(monkeypatch, {"docs://held"})
    noted: list[bool] = []
    monkeypatch.setattr(request_work, "note_labelled_row", lambda: noted.append(True))
    _stored(fake, _report_row([], [], [], []), [_item("docs://held", 3, kind=DOCUMENT)])
    out, *_ = _answered(h, _NoLogs(), run_id="r1")
    assert _listed(out) == [("n", "docs://held", "returned")]
    assert noted == []


# A document whose head is deleted, a document and a skill no row holds now, and a skill
# archived after its publish.
DELETED_DOC = _item("docs://deleted", 7, kind=DOCUMENT)
GONE = [_item("docs://gone", 6, kind=DOCUMENT), _item("gone-skill", 5, kind=SKILL)]
WITHDRAWN = _item("old-skill", 8, kind=SKILL)


def test_run_reliance_lists_a_deleted_document_and_no_item_no_row_holds(
    ledger, monkeypatch, caplog
) -> None:
    """Fails when run.reliance leaves out a document whose head is deleted, which a read of
    its passages at a past time still serves, or lists a document or a skill no row holds
    now, whose rows may have been labelled; or when the run that read those answers,
    counts statements, logs or notes otherwise than the run had it never read them."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _items_stored(
        monkeypatch, deleted_docs={"docs://deleted"}, absent={"docs://gone", "gone-skill"}
    )
    _counted_reads(fake)
    answers = []
    for items in ([DELETED_DOC, *GONE, SKILL_ITEM, CATCH_UP], [DELETED_DOC, SKILL_ITEM, CATCH_UP]):
        _stored(fake, _report_row([], [], [], []), items)
        answers.append(_answered(h, caplog, run_id="r1"))
    assert answers[0] == answers[1]
    assert _listed(answers[0][0]) == [
        ("n", "docs://deleted", "returned"),
        ("n", "deploy", "returned"),
        ("n", "dir:src", "returned"),
    ]


# A copy of another assigned source of `n`, verified now.
VERIFIED_SOURCE = "7b1e2c3d-4f5a-4b6c-8d7e-9f0a1b2c3d4e"
VERIFIED = assigned_uri(VERIFIED_SOURCE, "doc-2")


def _cards_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """The read of the withhold cards of native sources fails (`copy_freshness._native`)."""
    from server.knowledge.app import copy_freshness

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the withhold cards are not read")

    monkeypatch.setattr(copy_freshness.catalog_store, "withholding_cards", unread)


@pytest.mark.parametrize("state", ["read", "stamps-unread", "cards-unread"])
def test_run_reliance_lists_no_copy_a_read_withholds(ledger, monkeypatch, caplog, state) -> None:
    """Fails when run.reliance lists a copy of an assigned source nobody verified within the
    bound, which every read withholds (`copy_freshness.served`), or leaves out a copy of a
    source verified within it; or when the run that read the withheld copy answers, counts
    statements, logs or notes otherwise than the run had it never read it. Where the
    stamps cannot be read, no copy is listed and `degraded` says so, as a read of either
    answers it missing; where the withhold cards of native sources cannot be read, the
    copies are judged by their stamps and `degraded` says so."""
    from server.core.datetimes import utc_now
    from server.knowledge.app import copy_freshness

    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    if state == "stamps-unread":
        withheld = assigned_uri(SOURCE_ID, "doc-1")

        async def unread(*_a: Any, **_k: Any) -> Any:
            raise RuntimeError("the stamps are not read")

        monkeypatch.setattr(copy_freshness.store, "assigned_in", unread)
    else:
        withheld = withhold("o", "n")
        # Beside the stale stamp `withhold` keeps, VERIFIED's source verified now.
        stale = copy_freshness._cache.get(("o", "n"), ())
        fresh = copy_freshness.SourceStamp(VERIFIED_SOURCE, utc_now())
        copy_freshness._cache.put(("o", "n"), (*stale, fresh))
    if state == "cards-unread":
        _cards_unread(monkeypatch)
    _items_stored(monkeypatch)
    _counted_reads(fake)
    rest = [_item(VERIFIED, 5, kind=DOCUMENT), CATCH_UP]
    answers = []
    for items in ([_item(withheld, 6, kind=DOCUMENT), *rest], rest):
        _stored(fake, _report_row([], [], [], []), items)
        answers.append(_answered(h, caplog, run_id="r1"))
    assert answers[0] == answers[1]
    out, _, _, notes = answers[0]
    served = [] if state == "stamps-unread" else [("n", VERIFIED, "returned")]
    assert _listed(out) == [*served, ("n", "dir:src", "returned")]
    noted = {"stamps-unread": "copy_stamps_unread", "cards-unread": "source_withhold_unread"}
    assert notes == ([f"knowledge: {noted[state]}"] if state in noted else [])


@pytest.mark.parametrize("case", ["below-writer", "fenced"])
def test_run_reliance_lists_no_skill_a_read_of_its_revisions_finds_nothing_of(
    ledger, monkeypatch, caplog, case
) -> None:
    """Fails when run.reliance lists a skill a read of its revisions answers nothing for:
    to a caller below writer, a skill archived after its publish, which serves nothing
    now; to any caller, every skill of a namespace an unfinished erasure may be removing
    rows of (`past_reads.fenced`); or when the run that read those answers, counts
    statements, logs or notes otherwise than the run had it never read them. Below
    writer, the fence is read from the same oldest act in both, so the archived skill's
    older acts move nothing. A writer is listed the archived skill, as a read of its
    revisions answers it one."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    fenced = case == "fenced"
    fenced_from: list[Any] = []
    _items_stored(
        monkeypatch,
        withdrawn={"old-skill"},
        fenced=fenced,
        writer=fenced,
        fenced_from=fenced_from,
    )
    _counted_reads(fake)
    never = [DOC, CATCH_UP] if fenced else [SKILL_ITEM, DOC, CATCH_UP]
    answers = []
    for items in ([WITHDRAWN, SKILL_ITEM, DOC, CATCH_UP], never):
        _stored(fake, _report_row([], [], [], []), items)
        answers.append(_answered(h, caplog, run_id="r1"))
    assert answers[0] == answers[1]
    skill = [] if fenced else [("n", "deploy", "returned")]
    assert _listed(answers[0][0]) == [
        *skill,
        ("n", "docs://guide", "returned"),
        ("n", "dir:src", "returned"),
    ]
    if not fenced:
        assert fenced_from == [T0.replace(tzinfo=UTC)] * 2
        _items_stored(monkeypatch, withdrawn={"old-skill"})
        _stored(fake, _report_row([], [], [], []), [WITHDRAWN, CATCH_UP])
        out, *_ = _answered(h, caplog, run_id="r1")
        assert _listed(out) == [("n", "old-skill", "returned"), ("n", "dir:src", "returned")]


@pytest.mark.parametrize("cards", ["cards-read", "cards-unread"])
@pytest.mark.parametrize("keys", [[], ["docs://secret"]], ids=["every", "keys"])
def test_a_request_whose_receipts_are_all_of_hidden_documents_answers_as_one_that_holds_none(
    ledger, monkeypatch, caplog, keys, cards
) -> None:
    """Fails when run.reliance by request id finds a request whose only receipts, under the
    keys named and without them, are of a document and a skill hidden from the caller, or
    answers it otherwise than a request that holds no receipt, in `found`, the statements,
    the logs and the `degraded` notes, also while the withhold cards of native sources
    cannot be read: the withhold bound is applied to the documents served alone."""
    fake, _, h = ledger
    caplog.set_level(logging.DEBUG)
    _removal_unheld(monkeypatch)
    if cards == "cards-unread":
        _cards_unread(monkeypatch)
    _items_stored(monkeypatch, SECRET)
    _counted_reads(fake)

    async def label(org: str, namespace: str, request_id: str) -> Any:
        return runs_store.request_label(request_id, admin=[namespace], own_subjects=[]), False

    monkeypatch.setattr(h, "_request_label", label)
    # With `keys`, the read under them and then, to tell whether the request holds a
    # receipt, the read of every one.
    named = [i for i in SECRET_ITEMS if i["item_key"] in keys]
    answers = []
    for reads in (([named, SECRET_ITEMS] if keys else [SECRET_ITEMS]), [[]] * (1 + bool(keys))):
        fake.all += reads
        answers.append(_answered(h, caplog, request_id="q1", keys=keys))
    assert answers[0] == answers[1]
    assert answers[0][0]["found"] is False
    assert answers[0][3] == []
    reads = [params.get("keys", []) for params in _receipt_reads(fake)]
    assert reads == ([keys, []] if keys else [[]]) * 2


# The settings a statement's limits are sent as, which a read made under the caller-shaped
# ceilings carries lowered to them.
_LIMITS = (
    "max_rows_to_read",
    "max_memory_usage",
    "read_overflow_mode",
    "max_bytes_before_external_group_by",
)


class _LimitedCH(KeptCH):
    """KeptCH whose reads carry the limits the client sends them with
    (`ch.statement_settings`), with the settings of `extra`, and whose cap errors answer
    as the client answers them."""

    def __init__(self, path: Path, *setup: str, config: Path | None = None) -> None:
        super().__init__(path, *setup, config=config)
        self.extra: dict[str, Any] = {}

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: Any = None,
        external_data: Any = None,
    ) -> list[Any]:
        from server.core import ch as ch_core

        sent = ch_core.statement_settings(sql, settings)
        limits = {k: v for k, v in sent.items() if k in _LIMITS} | self.extra
        try:
            return await super().query_all(
                sql, params, settings=limits, external_data=external_data
            )
        except AssertionError as e:
            ch_core._raise_if_caller_cap(e)
            raise


def _hidden_receipts(opened: Any, count: int) -> str:
    """`count` receipts of the run of the memory item at `secret:read`, each of a version
    of its own."""
    at = (opened + timedelta(seconds=3)).isoformat(sep=" ", timespec="seconds")
    return (
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, version,"
        f" operation, run_id) SELECT '{at}', 'o', 'n', 'memory', 'secret:read', number + 1,"
        f" 'memory.get', 'r1' FROM numbers({count})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("hides", ["the-key", "every-memory-row"])
def test_receipts_of_keys_hidden_from_the_caller_take_no_part_in_the_reads_ceilings(
    monkeypatch, tmp_path: Path, hides: str
) -> None:
    """Fails when the receipts a run holds of a key the caller is not served decide whether
    run.reliance refuses it: past the rows a caller-shaped read may read they made it 422,
    where the same run without them answered. A run whose receipts of hidden keys take the
    read past that ceiling answers as the run without them, on the production table, its
    receipts in one part as merges leave them: of a key the caller's labels hide, and of
    every memory item of a namespace where they may hide a row, which the read reads with
    the other items of the granules it shares with them."""
    from server.settings import settings
    from server.tasks.app import run as h
    from server.tasks.app import run_as_served

    _counted_judgment(monkeypatch, {"secret:read"})
    # The document is stored, so a read of it finds it for the caller and it is listed.
    _items_stored(monkeypatch)
    if hides == "every-memory-row":
        _may_hide(monkeypatch)
    monkeypatch.setattr(settings, "ch_caller_shaped_max_rows_to_read", 100)
    opened = _opened()
    served = (
        _ledger_row(opened, {}),
        _receipt(opened, 1, "ci:flaky", "r1"),
        _receipt(opened, 2, "docs://guide", "r1", kind=DOCUMENT),
    )
    answers = []
    for name, hidden in (("held", (_hidden_receipts(opened, 1000),)), ("never", ())):
        path = tmp_path / name
        path.mkdir()
        ch = _LimitedCH(path, ddl("agent_runs"), ddl("read_receipts"))
        ch.create(*served, *hidden, "OPTIMIZE TABLE loom.read_receipts FINAL")
        with (
            patch.object(h, "get_client", return_value=ch),
            patch.object(run_as_served, "utc_now", return_value=T0.replace(tzinfo=UTC)),
        ):
            out = asyncio.run(
                h.handle_run_reliance(RunRelianceInput(org="o", namespace="n", run_id="r1"))
            )
        answers.append(out.model_dump())
    assert answers[0] == answers[1]
    listed = [(i["kind"], i["key"]) for i in answers[0]["items"]]
    if hides == "the-key":
        assert listed == [(DOCUMENT, "docs://guide"), (MEMORY, "ci:flaky")]
    else:
        assert listed == [(DOCUMENT, "docs://guide")]


# A clickhouse-local configuration that keeps a query log.
_QUERY_LOG = (
    "<clickhouse><query_log><database>system</database><table>query_log</table></query_log>"
    "</clickhouse>"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_receipt_read_answers_the_same_when_its_grouping_spills_to_disk(
    monkeypatch, tmp_path: Path
) -> None:
    """Fails when the receipt read answers otherwise once its grouping spills to disk, or
    when the threshold it is sent does not make it spill. Over the receipts of 20,000
    items, forty each, a threshold of one byte makes ClickHouse write the grouping out,
    and the items, their order, their pairs and the cut are those of the read that kept
    it in memory."""
    from tests.unit.clickhouse_local import run

    opened = _opened()
    at = (opened + timedelta(seconds=1)).isoformat(sep=" ", timespec="seconds")
    config = tmp_path / "query_log.xml"
    config.write_text(_QUERY_LOG)
    path = tmp_path / "db"
    path.mkdir()
    ch = _LimitedCH(path, ddl("read_receipts"), config=config)
    ch.create(
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, version,"
        f" content_sha256, operation, run_id) SELECT toDateTime('{at}') + number % 4, 'o',"
        " 'n', if(number % 50 = 0, 'document', 'memory'), concat('k', toString(number % 20000)),"
        " intDiv(number, 20000), toString(number % 7), 'memory.get', 'r1' FROM numbers(800000)",
    )
    label = runs_store.run_label("r1", (opened, opened + timedelta(seconds=5)))
    reported = [Reported("k7", 7)]

    def read(tag: str) -> list[Any]:
        ch.extra = {"log_queries": 1, "log_comment": tag}
        return asyncio.run(
            runs_store.receipted_items(ch, "o", "n", label, reported, memory_in=["n"])
        )

    kept = read("kept")
    monkeypatch.setattr(runs_store, "_RECEIPTS_SPILL_BYTES", 1)
    spilled = read("spilled")

    assert spilled == kept
    assert len(kept) == runs_store.DERIVED_LIMIT + 1 and kept[0].key == "k7"
    assert any(len(item.seen) > runs_store.RECEIPT_PAIRS for item in kept)
    logged = run(
        ["SYSTEM FLUSH LOGS"],
        "SELECT log_comment, ProfileEvents['ExternalAggregationWritePart'] AS parts"
        " FROM system.query_log WHERE type = 'QueryFinish' AND log_comment != ''",
        path=path,
        config=config,
    )
    parts = {row["log_comment"]: int(row["parts"]) for row in logged}
    assert parts["kept"] == 0 and parts["spilled"] > 0


# The gap the coverage of an answer whose memory items, documents and skills are unread
# names: of the receipts, whose list leaves them out.
UNREAD_GAP = {"kind": "receipts", "reason": "access_unchecked", "count": None}


def _unread_by(monkeypatch: pytest.MonkeyPatch, h: Any, case: str) -> None:
    """The judged items answer unread for `case`: the wait for Postgres fails, the key read
    passes its ceiling, the judgment runs past its time, or the run is past a bound."""
    if case == "behind":
        _behind(monkeypatch)
    elif case == "past-ceiling":
        _past_ceiling(monkeypatch)
    elif case == "slow":
        _slow(monkeypatch, h)
    else:
        monkeypatch.setattr(h, "STORED_KEYS_JUDGED_MAX", 3)


def _run_read(case: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The row of a run that read a document, a catch-up position and memory items, and
    those items: four for `items`, and for `keys` a report that names four keys, past the
    bound `_unread_by` sets."""
    row = _report_row(["ci:a"], [V], [], [])
    memory = [_item("ci:a", 1)]
    if case == "items":
        memory += [_item(f"ci:{n}", -n) for n in range(3)]
    elif case == "keys":
        row = _report_row(["ci:a"], [V], ["ci:b"], ["ci:c", "ci:d"])
    return row, memory


def _unread_reads(case: str, memory: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """What the receipt reads of `_run_read`'s run answer once its judged items answer
    unread for `case`: behind Postgres the read takes no item of a judged kind, and past
    the bound of items it is read again without them."""
    reads = [[CATCH_UP]] if case == "behind" else [[*memory, DOC, CATCH_UP]]
    if case == "items":
        reads.append([CATCH_UP])
    return reads


@pytest.mark.parametrize("case", ["behind", "past-ceiling", "slow", "items", "keys"])
def test_run_reliance_coverage_names_the_items_it_left_unread(ledger, monkeypatch, case) -> None:
    """Fails when an answer that leaves a run's memory items, documents and skills unread,
    and lists the catch-up position it kept, says it is complete: its coverage names the
    gap `access_unchecked` of the receipts beside the note `degraded` names, and its
    summary says those items are left out. The same run, judged, answers complete."""
    fake, _, h = ledger
    _counted_judgment(monkeypatch, set())
    row, memory = _run_read(case)
    _stored(fake, row, [*memory, DOC, CATCH_UP])
    judged, *_ = _answered(h, _NoLogs(), run_id="r1")
    assert judged["coverage"]["complete"] is True
    assert UNREAD_GAP not in judged["coverage"]["gaps"]
    _unread_by(monkeypatch, h, case)
    _stored(fake, row, *_unread_reads(case, memory))
    out, _, _, notes = _answered(h, _NoLogs(), run_id="r1")
    assert _listed(out) == [("n", "dir:src", "returned")]
    assert notes == ["run.reliance: stored_keys_unread"]
    assert out["coverage"]["complete"] is False
    assert UNREAD_GAP in out["coverage"]["gaps"]
    assert "memory, document and skill items are left out" in out["coverage"]["summary"]


def _dashboard_bounds() -> list[str]:
    """The reason texts by which the dashboard reads a `stored_keys_unread` note as a bound
    another try does not change (`UNREAD_BOUNDS` in `frontend/src/api/runs.ts`)."""
    source = (Path(__file__).parents[2] / "frontend/src/api/runs.ts").read_text()
    declared = re.search(r"const UNREAD_BOUNDS = \[(.*?)\];", source, re.S)
    assert declared, "frontend/src/api/runs.ts declares no UNREAD_BOUNDS"
    return re.findall(r'"([^"]+)"', declared.group(1))


@pytest.mark.parametrize(
    ("case", "bounds"),
    [
        ("items", ["past the bound of"]),
        ("keys", ["past the bound of"]),
        ("past-ceiling", ["KeyRowsPastCeiling"]),
        ("behind", []),
        ("slow", []),
    ],
)
def test_the_reason_of_an_unread_note_tells_the_dashboard_a_bound_from_a_retry(
    ledger, monkeypatch, case, bounds
) -> None:
    """Fails when the reason of the `stored_keys_unread` note run.reliance answers stops
    matching the texts the dashboard reads it by (`UNREAD_BOUNDS` in
    `frontend/src/api/runs.ts`), which decide whether it advises another try: a run past
    the bound of items or of keys, and a key read past its rows' ceiling, which another
    try meets again, name one of those texts; a failed wait for Postgres and a judgment
    past its time, which another try may pass, name none."""
    fake, _, h = ledger
    _counted_judgment(monkeypatch, set())
    row, memory = _run_read(case)
    _unread_by(monkeypatch, h, case)
    _stored(fake, row, *_unread_reads(case, memory))
    _, _, _, notes = _answered(h, _NoLogs(), reasons=True, run_id="r1")
    [note] = notes
    assert note.startswith("run.reliance: stored_keys_unread (")
    assert [bound for bound in _dashboard_bounds() if bound in note] == bounds


def test_a_request_whose_every_receipt_past_the_bound_is_a_memory_item_answers_found_false(
    ledger, monkeypatch
) -> None:
    """Fails when run.reliance by request id, narrowed by `keys` to receipts all hidden
    from the caller, finds the request, or answers it without the note and the coverage
    gap, when the read of every receipt of the request, which tells whether it holds any,
    is past the bound of items and holds memory items alone: those answer unread, so they
    do not find the request, and the answer says its memory items were left out."""
    fake, _, h = ledger
    _counted_judgment(monkeypatch, HIDDEN)
    monkeypatch.setattr(h, "STORED_KEYS_JUDGED_MAX", 3)

    async def label(org: str, namespace: str, request_id: str) -> Any:
        return runs_store.request_label(request_id, admin=[namespace], own_subjects=[]), False

    monkeypatch.setattr(h, "_request_label", label)
    every = [_item(f"ci:{n}", -n) for n in range(4)]
    fake.all += [[_item("secret:read", 1)], every, []]
    out, _, _, notes = _answered(h, _NoLogs(), request_id="q1", keys=["secret:read"])
    assert out["found"] is False
    assert notes == ["run.reliance: stored_keys_unread"]
    assert out["coverage"]["complete"] is False
    assert UNREAD_GAP in out["coverage"]["gaps"]
    reads = [(params["memory_in"], params["lim"]) for params in _receipt_reads(fake)]
    assert reads == [(["n"], 4), (["n"], 4), ([], runs_store.DERIVED_LIMIT + 1)]


@pytest.mark.parametrize("case", ["past-ceiling", "slow"])
def test_a_namespace_answered_unread_cancels_the_judgment_of_another_in_flight(
    ledger, monkeypatch, case
) -> None:
    """Fails when run.reliance of a run read in two namespaces fails, lists a memory item
    of either or a document, or leaves the other namespace's judgment running past the
    answer, when one namespace's judgment passes its keys' ceiling, or runs past what is
    left of the op's budget, while the other's is in flight: the namespaces are judged
    side by side under one deadline, so the first to answer unread cancels the rest, and
    the answer names `stored_keys_unread` and its coverage gap. The note's reason is the
    ceiling's when the ceiling ended the judgment, not the deadline's, so judging one
    namespace at a time, or gathering the failure only once every namespace ends, fails
    here too."""
    from server.memory import store as memory_repo
    from server.memory.domain.search_types import KeyRowsPastCeiling

    fake, _, h = ledger
    in_flight = asyncio.Event()
    cut: list[str] = []

    async def hidden_keys(org: str, namespace: str, keys: Any, **_: Any) -> Any:
        if namespace == "team" and case == "past-ceiling":
            await in_flight.wait()
            raise KeyRowsPastCeiling("1 key answered more than 20000 label rows")
        in_flight.set()
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cut.append(namespace)
            raise
        return await _none_hidden(org, namespace, keys)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    if case == "slow":
        monkeypatch.setattr(h, "judged_budget_ms", lambda *_, **__: 0)
        monkeypatch.setattr(h, "_STORED_KEYS_MIN_S", 0.05)
    # What was cut once the op answered, before the event loop's end cancels what is left.
    at_answer: list[list[str]] = []
    handle = h.handle_run_reliance

    async def handled(input: RunRelianceInput) -> Any:
        out = await handle(input)
        at_answer.append(sorted(cut))
        return out

    monkeypatch.setattr(h, "handle_run_reliance", handled)
    team = _item("ci:b", 2, namespace="team")
    _stored(fake, _report_row(["ci:a"], [V], [], []), [_item("ci:a", 1), team, DOC, CATCH_UP])
    with _readable(h, "team"):
        out, _, _, notes = _answered(h, _NoLogs(), reasons=True, run_id="r1", namespaces=["team"])
    assert _listed(out) == [("n", "dir:src", "returned")]
    reason = "KeyRowsPastCeiling" if case == "past-ceiling" else "TimeoutError"
    assert notes == [f"run.reliance: stored_keys_unread ({reason})"]
    assert UNREAD_GAP in out["coverage"]["gaps"]
    assert at_answer == [["n"] if case == "past-ceiling" else ["n", "team"]]


def test_run_reliance_coverage_names_no_unread_gap_where_the_labels_may_hide_a_row(
    ledger, monkeypatch
) -> None:
    """Fails when the coverage of a caller whose labels may hide a row of the run's
    namespace names the memory items unread: such a caller is listed no memory item there
    and gets no note, whatever the run read."""
    fake, _, h = ledger
    _may_hide(monkeypatch)
    _counted_judgment(monkeypatch, set())
    _stored(fake, _report_row(["ci:flaky"], [V], [], []), [DOC])
    out, _, _, notes = _answered(h, _NoLogs(), run_id="r1")
    assert notes == []
    assert out["coverage"]["complete"] is True


def test_a_request_whose_wait_for_postgres_fails_answers_found_false_with_its_items_unread(
    ledger, monkeypatch
) -> None:
    """Fails when run.reliance by request id, while the wait for Postgres fails, fails the
    op, finds a request whose receipts are all of memory items, documents or skills, or
    answers it without the note and the coverage gap: those items are unread, so a request
    found by them alone answers `found: false` with the note and the gap
    `access_unchecked`."""
    fake, _, h = ledger
    _behind(monkeypatch)

    async def label(org: str, namespace: str, request_id: str) -> Any:
        return runs_store.request_label(request_id, admin=[namespace], own_subjects=[]), False

    monkeypatch.setattr(h, "_request_label", label)
    fake.all.append([])
    out, _, _, notes = _answered(h, _NoLogs(), request_id="q1")
    assert out["found"] is False
    assert notes == ["run.reliance: stored_keys_unread"]
    assert out["coverage"]["complete"] is False
    assert UNREAD_GAP in out["coverage"]["gaps"]
    assert [params["memory_in"] for params in _receipt_reads(fake)] == [[]]
    assert [params["recalled"] for params in _receipt_reads(fake)] == [UNJUDGED]


def test_run_reliance_waits_once_for_every_namespace_it_reads_and_their_shadows(
    ledger, monkeypatch
) -> None:
    """Fails when run.reliance waits for Postgres other than once, before its receipt read,
    for the run's namespace, each other namespace the call names and the shadow of each:
    a named namespace left out would raise the wait's 503 inside the judgment of its
    keys."""
    from server.memory import store as memory_repo
    from server.memory.app.search import pg_validation

    fake, _, h = ledger
    monkeypatch.setattr(memory_repo, "hidden_keys", _none_hidden)
    waits: list[list[str]] = []

    async def admit(org: str, namespaces: Any, *_: Any, **__: Any) -> bool:
        waits.append(list(namespaces))
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    _stored(fake, _report_row([], [], [], []), [_item("ci:a", 1, namespace="team"), DOC])
    with _readable(h, "team"):
        out, *_ = _answered(h, _NoLogs(), run_id="r1", namespaces=["team"])
    assert _listed(out) == [("team", "ci:a", "returned"), ("n", "docs://guide", "returned")]
    assert waits == [["n", "n~derived", "team", "team~derived"]]


def test_run_reliance_judges_no_key_of_a_namespace_the_scope_it_waited_under_may_narrow(
    ledger, monkeypatch
) -> None:
    """Fails when run.reliance lists a per-item decision's key of a namespace whose own
    scope keeps every row while the scope its wait followed, loaded once over every
    namespace the call names, may leave rows of it out (here an entry that lapsed between
    the two loads): the wait skipped the revisions that scope does not admit, an owed
    tombstone at the key among them, so ClickHouse still holds the key's old row live, and
    the live-row check would serve the key. A namespace both scopes read whole is judged
    as before."""
    from server.core import label_scope
    from server.core.label_scope import LabelScope
    from server.memory import store as memory_repo
    from server.memory.app.search import pg_validation

    fake, _, h = ledger
    waited = LabelScope(targets=("n", "team"), unheld={"n": ("src#1:everyone",)})
    assert not label_scope.keeps_every_row(waited, "n")
    assert label_scope.keeps_every_row(waited, "team")

    async def caller_scope(org: str, namespaces: Any) -> LabelScope:
        return waited

    async def admit(*_: Any, **__: Any) -> bool:
        return False

    async def old_row_live(org: str, namespace: str, keys: Any, **_: Any) -> list[Any]:
        return [{"memory_key": k, "tombstoned_at": None} for k in keys]

    monkeypatch.setattr(pg_validation, "caller_scope", caller_scope)
    monkeypatch.setattr(pg_validation, "admit", admit)
    monkeypatch.setattr(memory_repo, "hidden_keys", _none_hidden)
    monkeypatch.setattr(memory_repo, "rows_at_keys", old_row_live)
    _stored(
        fake,
        _report_row([], [], [], []),
        [_item(ITEM, 1), _item("ci:a", 2, namespace="team"), DOC],
    )
    with _readable(h, "team"):
        out, *_ = _answered(h, _NoLogs(), run_id="r1", namespaces=["team"])
    assert _listed(out) == [("team", "ci:a", "returned"), ("n", "docs://guide", "returned")]
