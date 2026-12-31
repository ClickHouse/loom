"""A `memory.bulk_set` audit row names no verdict a peer carrying a removal entry decided.

The batch path writes only unlabelled rows, and its conflict check reads the target's own
rows the writer's label scope admits, less every row that carries a lapsed removal entry
(`label_scope.beside_write`): its peers are unlabelled rows and rows that carry a removal
entry standing at the write, never a shadow row, a labelled row or a row whose entry
lapsed. The batch's one audit row is filed under the namespace and judged when it is
listed (`audit_label.served`): a removal entry standing at the write may lapse later or go
unread for a reader at list time, who is then not served the peer but still lists the row.
So the check also reaches the verdict the rows that carry no removal reach alone
(`ConflictResult.unlabelled`), and an entry whose verdict differs from it, or that retires
or marks a peer it does not, is named in neither `merged` nor `rejected_pinned` and
counted in neither `duplicates` nor `conflicted`: that reader is served the row a batch
would leave without that peer, an entry the peer kept from landing named as one never
sent. An entry whose verdict an unlabelled row reached is named as before, a row carrying a
removal entry read beside it or not. The row keeps only the labels of the rows it wrote, so
its writer is served it whatever removals the writer holds later.

The two label scopes stand for the two times: `WRITER` is the writer's at the write, when
the peer's entry stands (nothing unheld), and `READER` another reader's at list time, once
the entry lapsed and that reader does not hold it (`unheld`).
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.core import audit_label, label_scope
from server.core.label_scope import LabelScope
from server.memory.api.models_bulk import _BulkSetResult
from server.memory.app import bulk_set
from server.memory.app import conflicts as cf
from server.memory.app.bulk_rows import _BulkWriteState, _copy_verdict, _Step
from server.memory.app.bulk_verdicts import apply_bulk_verdicts, stamp_proposals
from server.memory.domain.conflicts import ConflictPeer, ConflictResult
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.store import conflict_candidates, pg_memory
from server.observability import audit

ORG, NAMESPACE = "o", "n"
REMOVAL = "finance#0:default_label"
# The writer at the write, when the peer's removal entry stands, and another reader of the
# namespace at list time, once the entry lapsed and that reader does not hold it.
WRITER = LabelScope(targets=(NAMESPACE,))
READER = LabelScope(targets=(NAMESPACE,), unheld={NAMESPACE: (REMOVAL,)})
# The entry the peer is near; the other entry of the batch meets no peer.
NEAR, OTHER = "k1", "k0"
_OTHER_VALUE = "The office plant needs water on Mondays"

# Per verdict: the near entry's value, the peer's columns, the batch's run, and whether the
# entry lands beside the peer.
_CASES: dict[str, tuple[str, dict[str, Any], str, bool]] = {
    "merge": ("The deploy window is Friday", {"value": "The deploy window is Friday"}, "-", False),
    "rejected": (
        "The deploy window is Friday",
        {"value": "The deploy window is Tuesday", "dist": 0.01, "pinned": 1},
        "-",
        False,
    ),
    # A run's restatement of a row written outside it is stored as the run's duplicate.
    "duplicate": (
        "The deploy window is Friday",
        {"value": "The deploy window is Friday"},
        "run-7",
        True,
    ),
    "conflict": (
        "PR 1 is about the merge join",
        {"value": "PR 1 has a bug in the hash join", "dist": 0.08},
        "-",
        True,
    ),
}


# The field of the audit row each verdict is named under.
_FIELD = {
    "merge": "merged",
    "rejected": "rejected_pinned",
    "duplicate": "duplicates",
    "conflict": "conflicted",
}


def _named(subject: dict[str, Any]) -> dict[str, Any]:
    return {f: subject[f] for f in _FIELD.values()}


def _peer(**columns: Any) -> dict[str, Any]:
    """A stored row of the namespace as the peer read returns it, carrying the removal
    entry."""
    return {
        "memory_id": "p1",
        "memory_key": "peer",
        "value": "",
        "pinned": 0,
        "namespace": NAMESPACE,
        "agent": "ag",
        "user_id": "u",
        "session_id": "s",
        "run_id": "-",
        "valid_at": None,
        "source_class": "",
        "undecided": False,
        "scope_tags": [],
        "dist": 0.0,
        "reach_removed": [REMOVAL],
        **columns,
    }


class _PeerCH:
    """Answers each peer statement of the near entry's check with `peers`, and every other
    statement with no row."""

    def __init__(self, peers: list[dict[str, Any]]) -> None:
        self.peers = peers

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if (params or {}).get("self_key") == NEAR and "loom.conflict_allowlist" not in sql:
            # The pinned statement reads only pinned rows, as `pinned_peers_sql` does.
            pinned = "pinned = 1" in sql
            return [dict(p) for p in self.peers if not pinned or p.get("pinned")]
        return []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        return None


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The conflict check's namespace reads answered as the defaults; the peers the near
    entry's check finds, for the test to fill."""
    peers: list[dict[str, Any]] = []
    ch = _PeerCH(peers)
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def threshold(*a: Any, **k: Any) -> float:
        return 0.85

    async def duplicate_threshold(*a: Any, **k: Any) -> float:
        return 0.97

    async def allowlisted(*a: Any, **k: Any) -> dict[str, tuple[str, str]]:
        return {}

    async def policy(*a: Any, **k: Any) -> str:
        return "auto_reinforce"

    monkeypatch.setattr(cf, "_resolve_threshold", threshold)
    monkeypatch.setattr(cf, "_resolve_duplicate_threshold", duplicate_threshold)
    monkeypatch.setattr(cf, "_allowlisted_keys", allowlisted)
    monkeypatch.setattr(cf, "namespace_conflict_policy", policy)
    # The check reads its peers down to the resolver's floor (cosine 0.60), past the
    # conflict threshold.
    monkeypatch.setattr(cf.settings, "memory_conflict_resolver_enabled", True)
    return peers


async def _batch(
    monkeypatch: pytest.MonkeyPatch, keys: tuple[str, ...], value: str, run_id: str
) -> tuple[dict[str, Any], str]:
    """The subject of the audit row of a batch of `keys`, the near entry's value `value`,
    judged as the batch path judges it, and the verdict of the near entry's last result
    ('' when not sent)."""
    values = {OTHER: _OTHER_VALUE, NEAR: value}
    write = NS(org=ORG, namespace=NAMESPACE, agent="ag", user_id="-", session_id="-", run_id=run_id)
    rows = [
        {
            "memory_key": k,
            "memory_id": f"id-{k}",
            "memory_type": "semantic",
            "content_sha256": f"sha-{k}",
            "source_trace": "",
            "tags": [],
        }
        for k in keys
    ]
    entries = [NS(memory_type="semantic", memory_key=k) for k in keys]
    verdicts = await bulk_set._bulk_conflict_verdicts(
        write,
        rows,
        [(e, values[e.memory_key], [], None, None) for e in entries],
        [(i, values[k], values[k], k) for i, k in enumerate(keys)],
        [[0.1, 0.2, 0.3] for _ in keys],
        floors={"semantic": (0.85, 0.85)},
        ns_row=None,
    )
    results = [NS(memory_key=k, version=1, memory_id=f"id-{k}") for k in keys]
    plan = apply_bulk_verdicts(
        rows,
        [{"memory_key": k, "status": "active"} for k in keys],
        list(range(len(keys))),
        results,
        verdicts,
        stale_rows=set(),
        landed_rows={id(r) for r in rows},
    )
    emitted: list[dict[str, Any]] = []

    async def emit(**fields: Any) -> None:
        emitted.append(fields["subject"])

    monkeypatch.setattr(audit, "emit", emit)
    await bulk_set._audit_bulk_write(write, plan.memory_rows, plan)
    near = next((r.conflict_verdict for r in reversed(results) if r.memory_key == NEAR), "")
    return (emitted[0] if emitted else {}), near


async def _served(
    monkeypatch: pytest.MonkeyPatch, scope: LabelScope, subject: dict[str, Any]
) -> tuple[bool, str]:
    """Whether a reader of label scope `scope` is served the audit row of `subject`, and
    what it is served of it."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)
    stored = json.dumps(audit_label.stored_subject(ORG, NAMESPACE, subject), sort_keys=True)
    (ok,) = await audit_label.served(ORG, [stored])
    return ok, audit_label.without_labels(stored) if ok else ""


@pytest.mark.parametrize("verdict", list(_CASES))
async def test_a_reader_is_served_the_batch_row_it_would_be_without_a_peer_hidden_from_it(
    monkeypatch: pytest.MonkeyPatch, gate: list[dict[str, Any]], verdict: str
) -> None:
    """Two worlds, a peer carrying a removal entry that stood at the write and lapsed for the
    reader since, and none: the reader is served the same audit row in both, an entry that lands beside the peer as one that
    met none and an entry the peer kept from landing as one never sent. Fails when the
    row names a verdict reached on that peer (`merged`, `rejected_pinned`) or counts one
    (`duplicates`, `conflicted`); its writer is served it either way."""
    value, columns, run_id, lands = _CASES[verdict]
    gate[:] = [_peer(**columns)]
    hidden, met = await _batch(monkeypatch, (OTHER, NEAR), value, run_id)
    assert met == verdict
    gate[:] = []
    missing, _ = await _batch(monkeypatch, (OTHER, NEAR) if lands else (OTHER,), value, run_id)
    assert await _served(monkeypatch, READER, hidden) == await _served(monkeypatch, READER, missing)
    assert (await _served(monkeypatch, WRITER, hidden))[0]


@pytest.mark.parametrize("verdict", list(_CASES))
async def test_a_verdict_beside_a_row_every_reader_reads_is_named(
    monkeypatch: pytest.MonkeyPatch, gate: list[dict[str, Any]], verdict: str
) -> None:
    """Fails when the batch row stops naming a verdict reached on a peer that carries no
    label, which every reader of the namespace is served."""
    value, columns, run_id, _lands = _CASES[verdict]
    gate[:] = [_peer(**columns, reach_removed=[])]
    subject, met = await _batch(monkeypatch, (OTHER, NEAR), value, run_id)
    assert met == verdict
    assert _named(subject) == _expected(verdict)
    assert (await _served(monkeypatch, READER, subject))[0]


def _expected(verdict: str, sent: int = 1) -> dict[str, Any]:
    """The audit row's verdict fields when the near entry, sent `sent` times, is named
    under `verdict`: each time, but a conflict once, which only the entry that stands of
    the key marks (`bulk_verdicts._settling_rows`)."""
    expected: dict[str, Any] = {
        "merged": [],
        "rejected_pinned": [],
        "duplicates": 0,
        "conflicted": 0,
    }
    times = 1 if verdict == "conflict" else sent
    field = _FIELD[verdict]
    expected[field] = [NEAR] * times if field in ("merged", "rejected_pinned") else times
    return expected


# A row that carries the removal, read beside the peer that decides the verdict: far
# enough from every value of the cases to decide none (cosine 0.7, above the floor the
# resolver reads down to and below the conflict threshold).
_BESIDE = {
    "memory_id": "p2",
    "memory_key": "beside",
    "value": "The office coffee machine takes oat milk",
    "dist": 0.3,
}


@pytest.mark.parametrize("sent", [1, 2], ids=["once", "twice"])
@pytest.mark.parametrize("verdict", list(_CASES))
async def test_a_verdict_a_row_every_reader_reads_reached_is_named_beside_a_hidden_row(
    monkeypatch: pytest.MonkeyPatch, gate: list[dict[str, Any]], verdict: str, sent: int
) -> None:
    """Two worlds, a row carrying a removal entry that lapsed for the reader since the write,
    read beside the unlabelled peer that decides the near entry's verdict, and none: the reader is served the same
    audit row in both, naming the verdict, for the near entry sent once and twice. Fails
    when a row read beside the peer, which decides nothing, takes the entry out of the
    row."""
    value, columns, run_id, _lands = _CASES[verdict]
    keys = (OTHER, *[NEAR] * sent)
    gate[:] = [_peer(**columns, reach_removed=[]), _peer(**_BESIDE)]
    beside, met = await _batch(monkeypatch, keys, value, run_id)
    assert met == verdict
    gate[:] = [_peer(**columns, reach_removed=[])]
    alone, _ = await _batch(monkeypatch, keys, value, run_id)
    assert _named(alone) == _expected(verdict, sent)
    assert await _served(monkeypatch, READER, beside) == await _served(monkeypatch, READER, alone)
    assert (await _served(monkeypatch, WRITER, beside))[0]


def _result(verdict: str, *, unlabelled: str | None, **more: Any) -> ConflictResult:
    """A verdict on peer p1, and the one the unlabelled rows reach alone: the same one on the
    same peers when it has the same name, else one on none."""
    peer = ConflictPeer(
        memory_id="p1", memory_key="peer", similarity=0.99, pinned=False, canonical=""
    )
    alone = None
    if unlabelled is not None:
        same = unlabelled == verdict
        alone = ConflictResult(
            verdict=unlabelled, peers=[peer] if same else [], **(more if same else {})
        )
    return ConflictResult(verdict=verdict, peers=[peer], unlabelled=alone, **more)


@pytest.mark.parametrize("unlabelled", [None, "merge"], ids=["plain", "same_alone"])
def test_a_verdict_is_filed_later_as_its_entry_is_named(unlabelled: str | None) -> None:
    """A repeat of a merged entry (`_copy_verdict`) and a substitution a proposal files under
    `conflicted` (`stamp_proposals`) are named in the audit row when the rows every reader
    reads reach the verdict alone, and left out with the entry when a labelled row decided
    it. Fails when either is named while its entry is not, or the reverse."""
    rows = [
        {"memory_key": "m", "memory_id": "id-m", "memory_type": "semantic", "tags": []},
        {"memory_key": "r", "memory_id": "id-r", "memory_type": "semantic", "tags": []},
    ]
    peer = ConflictPeer(
        memory_id="p2", memory_key="peer2", similarity=0.9, pinned=False, canonical=""
    )
    verdicts = {
        0: _result(
            "merge", unlabelled=unlabelled, existing_memory_id="p1", existing_namespace=NAMESPACE
        ),
        1: _result(
            "refines",
            unlabelled=None if unlabelled is None else "refines",
            refined_peers=[peer],
        ),
    }
    labelled = {
        0: _result(
            "merge", unlabelled="clear", existing_memory_id="p1", existing_namespace=NAMESPACE
        ),
        1: _result("refines", unlabelled="clear", refined_peers=[peer]),
    }
    for checked, named in ((verdicts, True), (labelled, False)):
        results = [_BulkSetResult(memory_key=r["memory_key"], version=1) for r in rows]
        plan = apply_bulk_verdicts(
            rows,
            [{"memory_key": r["memory_key"]} for r in rows],
            [0, 1],
            results,
            checked,
            stale_rows=set(),
            landed_rows={id(r) for r in rows},
        )
        merged = _Step(result=results[0], entry=None, row=rows[0])
        repeat = _BulkSetResult(memory_key="m", version=1)
        _copy_verdict(
            NS(restated=[]), plan, _Step(result=repeat, entry=None, row={}, repeats=merged)
        )
        stamp_proposals(plan)
        assert (plan.merged, plan.conflicted) == (["m", "m"], ["r"])
        expected = (["m", "m"], ["r"]) if named else ([], [])
        assert (plan.audited.merged, plan.audited.conflicted) == expected


def test_the_audit_row_names_its_entries_in_the_order_they_were_sent() -> None:
    """Fails when an entry a row carrying a removal entry decided takes another entry of its
    key out of its place: `merged` would read [j, k] where the batch without that row names
    [k, j], and a batch past the row's 50 names would name another set."""
    rows = [
        {"memory_key": k, "memory_id": f"id-{k}", "memory_type": "semantic", "tags": []}
        for k in ("k", "j", "k")
    ]
    merge = {"existing_memory_id": "p1", "existing_namespace": NAMESPACE}
    verdicts = {
        0: _result("merge", unlabelled=None, **merge),
        1: _result("merge", unlabelled=None, **merge),
        2: _result("merge", unlabelled="clear", **merge),
    }
    plan = apply_bulk_verdicts(
        rows,
        [{"memory_key": r["memory_key"]} for r in rows],
        [0, 1, 2],
        [_BulkSetResult(memory_key=r["memory_key"], version=1) for r in rows],
        verdicts,
        stale_rows=set(),
        landed_rows={id(r) for r in rows},
    )
    assert (plan.merged, plan.audited.merged) == (["k", "j", "k"], ["k", "j"])


# The peers of the cases settled after the insert: L carries a removal entry that lapsed
# for the reader since the write and outranks the batch's rows, so its retirement is
# refused; P carries none and retires.
_L = ConflictPeer(memory_id="L", memory_key="l", similarity=0.9, pinned=False, canonical="")
_P = ConflictPeer(memory_id="P", memory_key="p", similarity=0.9, pinned=False, canonical="")


def _verdict(verdict: str, *peers: ConflictPeer, alone: ConflictResult | None = None) -> Any:
    refined = list(peers) if verdict == "refines" else []
    return ConflictResult(
        verdict=verdict, peers=list(peers), refined_peers=refined, unlabelled=alone
    )


async def _settled_subject(
    monkeypatch: pytest.MonkeyPatch, checked: dict[str, Any], *, flagged: set[str]
) -> dict[str, Any]:
    """The audit row's subject of a batch of the entries of `checked` (key -> its verdict)
    once its verdicts settle after the insert (`bulk_set._bulk_settle_verdicts`): a
    retirement of L is refused and flags the entry's row, any other peer retires, and a
    conflict mark lands while one of its peers is live. `flagged`: the rows the batch's
    same-key supersession or outranked pairs flagged before."""
    rows = [
        {
            "memory_key": k,
            "memory_id": f"id-{k}",
            "memory_type": "semantic",
            "content_sha256": f"sha-{k}",
            "source_trace": "",
            "tags": [],
        }
        for k in checked
    ]
    results = [_BulkSetResult(memory_key=k, version=1) for k in checked]
    plan = apply_bulk_verdicts(
        rows,
        [{"memory_key": k} for k in checked],
        list(range(len(rows))),
        results,
        dict(enumerate(checked.values())),
        stale_rows=set(),
        landed_rows={id(r) for r in rows},
    )
    retired: set[str] = set()

    async def apply_refines(
        *, new_memory_id: str, refined_peers: list[Any], refused: list[str], **k: Any
    ) -> None:
        for peer in refined_peers:
            if peer.memory_id == _L.memory_id:
                refused.append(peer.memory_id)
                k["flagged"].add(new_memory_id)
            else:
                retired.add(peer.memory_id)

    async def mark_peers_conflicted(*, peer_ids: list[str], **_k: Any) -> str:
        return "conflict" if set(peer_ids) - retired else "clear"

    monkeypatch.setattr(cf, "apply_refines", apply_refines)
    monkeypatch.setattr(cf, "mark_peers_conflicted", mark_peers_conflicted)
    state = _BulkWriteState(reinforce=False)
    state.results = results
    state.key_of = {r["memory_id"]: r["memory_key"] for r in rows}
    state.flagged = set(flagged)
    write = NS(org=ORG, namespace=NAMESPACE, agent="ag", user_id="-", session_id="-", run_id="-")
    await bulk_set._bulk_settle_verdicts(None, write, state, plan)
    emitted: list[dict[str, Any]] = []

    async def emit(**fields: Any) -> None:
        emitted.append(fields["subject"])

    monkeypatch.setattr(audit, "emit", emit)
    await bulk_set._audit_bulk_write(write, plan.memory_rows, plan)
    return emitted[0]


@pytest.mark.parametrize("flagged_before", [False, True], ids=["refusal", "flagged_before"])
async def test_a_refused_retirement_of_a_hidden_row_flags_no_entry_in_the_audit_row(
    monkeypatch: pytest.MonkeyPatch, flagged_before: bool
) -> None:
    """Two worlds, a substitution of L and P, L outranking the new row, and one of P alone:
    the reader is served the same audit row in both. L's refused retirement flags the
    entry's row `conflicted`, which the batch without L never does, so the row counts it
    in neither; a row the batch flagged before its retirements is counted in both. Fails
    when the flag of a substitution that retires a peer its verdict alone does not is
    counted. A refused retirement of a row every reader reads is counted."""
    before = {f"id-{NEAR}"} if flagged_before else set()
    hidden = await _settled_subject(
        monkeypatch,
        {NEAR: _verdict("refines", _L, _P, alone=_verdict("refines", _P))},
        flagged=before,
    )
    missing = await _settled_subject(monkeypatch, {NEAR: _verdict("refines", _P)}, flagged=before)
    assert hidden["conflicted"] == missing["conflicted"] == int(flagged_before)
    assert await _served(monkeypatch, READER, hidden) == await _served(monkeypatch, READER, missing)
    shown = await _settled_subject(monkeypatch, {NEAR: _verdict("refines", _L)}, flagged=set())
    assert shown["conflicted"] == 1


async def test_a_conflict_mark_left_on_a_hidden_row_alone_counts_no_entry_in_the_audit_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds, an entry in conflict with L and P, and with P alone, while another entry
    of the batch retires P: the reader is served the same audit row in both. With L the
    mark lands on L alone and holds; without it the mark finds no live peer and the entry
    is clear. Fails when an entry whose verdict marks a peer its verdict alone does not is
    counted."""
    other = _verdict("refines", _P)
    hidden = await _settled_subject(
        monkeypatch,
        {OTHER: other, NEAR: _verdict("conflict", _L, _P, alone=_verdict("conflict", _P))},
        flagged=set(),
    )
    missing = await _settled_subject(
        monkeypatch, {OTHER: other, NEAR: _verdict("conflict", _P)}, flagged=set()
    )
    assert hidden["conflicted"] == missing["conflicted"] == 0
    assert await _served(monkeypatch, READER, hidden) == await _served(monkeypatch, READER, missing)


async def _check(rows: list[dict[str, Any]], *, batch: bool = True) -> ConflictResult:
    """The near entry's check, judging the conflict case's value against `rows`, as a
    batch's check (`batch`) or a point write's."""
    return await cf.check_on_commit(
        unlabelled_verdict=batch,
        org=ORG,
        namespace=NAMESPACE,
        agent="ag",
        memory_type="semantic",
        memory_key=NEAR,
        new_value=_CASES["conflict"][0],
        new_embedding=[0.1, 0.2, 0.3],
        new_user_id="-",
        candidate_rows=rows,
        write_scope=EVERYWHERE_KEY,
    )


@pytest.mark.parametrize(
    ("row", "labelled"),
    [
        ({}, False),
        ({"reach_removed": [REMOVAL]}, True),
        ({"namespace": f"{NAMESPACE}~derived", "label_set_id": 7}, True),
    ],
    ids=["plain", "removal", "shadow"],
)
async def test_a_verdict_carries_the_one_the_rows_every_reader_reads_reach_alone(
    gate: list[dict[str, Any]], row: dict[str, Any], labelled: bool
) -> None:
    """Fails when a batch's check loses the verdict its unlabelled rows reach alone once it
    read a row that carries a label (`audit_label.label_of`: for a batch, a removal entry
    standing at the write), the only place a batch learns it, or carries one when it read no such row, or a point write's check, which nothing
    reads it for, reaches it."""
    peer = {**_peer(**_CASES["conflict"][1]), "reach_removed": []}
    assert (await _check([{**peer, **row}], batch=False)).unlabelled is None
    result = await _check([{**peer, **row}])
    assert result.verdict == "conflict"
    assert (result.unlabelled is not None) is labelled
    if result.unlabelled is not None:
        assert result.unlabelled.verdict == "clear"
    beside = await _check([peer, {**_peer(**_BESIDE), "reach_removed": [], **row}])
    assert beside.verdict == "conflict" and beside.read_ids == {"p1", "p2"}
    assert (beside.unlabelled is not None) is labelled
    if beside.unlabelled is not None:
        assert beside.unlabelled.verdict == "conflict"


def test_every_peer_read_keeps_the_removals_its_rows_carry() -> None:
    """The peer statements read each row's `reach_removed`, and a Postgres head keeps it on
    its way to the check. Fails when one stops reading it: a peer that carries a removal
    entry, which may lapse later for a reader, would read as one every reader of the
    namespace is served whenever its row is listed."""
    for sql in (conflict_candidates._PEER_ROWS_SQL, conflict_candidates.pinned_peers_sql()):
        columns = sql.split("FROM loom.memory", 1)[0]
        assert re.search(r"\breach_removed\b", columns), sql
    head = {
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "memory_key": "k",
        "value": '"Deploys happen on Tuesday"',
        "namespace": NAMESPACE,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "reach_removed": [REMOVAL],
    }
    assert cf.peer_row(head)["reach_removed"] == [REMOVAL]


async def test_a_postgres_head_the_writer_holds_reaches_the_check_with_its_removal(
    monkeypatch: pytest.MonkeyPatch, gate: list[dict[str, Any]]
) -> None:
    """Stage B from the Postgres heads (`conflicts._peer_heads`) keeps a head that carries a
    removal entry standing at the write, leaves out one whose entry lapsed, and hands the
    kept one to the check with its removal, so the check reaches the verdict without it
    too. Fails when the head loses `reach_removed` on the way."""
    lacked = "hr#0:default_label"
    writer = label_scope.beside_write(
        LabelScope(targets=(NAMESPACE,), unheld={NAMESPACE: (lacked,)}), 0
    )
    removals = {"kept": [REMOVAL], "hidden": [lacked]}
    value = _CASES["conflict"][1]["value"]

    async def heads_by_keys(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        return {
            k: {
                "namespace": NAMESPACE,
                "agent": "ag",
                "user_id": "-",
                "session_id": "-",
                "memory_key": k[-1],
                "memory_id": f"id-{k[-1]}",
                "memory_type": "semantic",
                "value": value,
                "status": "active",
                "reach_removed": removals[k[-1]],
                "label_set_id": 0,
                "tags": [],
            }
            for k in keys
        }

    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    monkeypatch.setattr(cf, "_live_peer", lambda _h: True)
    candidates = [
        {"namespace": NAMESPACE, "agent": "ag", "user_id": "-", "session_id": "-", "memory_key": k}
        for k in removals
    ]
    rows = await cf._peer_heads({"org": ORG, "ns": NAMESPACE, "mt": "semantic"}, candidates, writer)
    assert [(r["memory_key"], r["reach_removed"]) for r in rows] == [("kept", [REMOVAL])]
    result = await _check([{**rows[0], "dist": 0.08}])
    assert result.verdict == "conflict"
    assert result.unlabelled is not None and result.unlabelled.verdict == "clear"
