"""A `memory.bulk_set` audit row names no merge or refusal that turns on a peer some reader
of its namespace may not read.

The batch path writes only unlabelled rows, and its conflict check reads the target's own
rows the writer's label scope admits, less every row that carries a lapsed removal entry
(`label_scope.beside_write`): its peers are unlabelled rows and rows that carry a removal
entry standing at the write. The batch's one audit row is filed under the namespace and
judged when it is listed (`audit_label.served`): a removal entry standing at the write may
lapse later or go unread for a reader at list time, who is then not served the peer but
still lists the row. So the check also reaches the verdict the rows that carry no removal
reach alone (`ConflictResult.unlabelled`), and an entry merged or refused where those rows
alone reach another verdict is named in neither `merged` nor `rejected_pinned`: no stored
row shows that verdict, and that reader is served the row a batch would leave without the
peer, an entry the peer kept from landing named as one never sent. An entry merged or
refused where the unlabelled rows reach the same verdict alone is named as before, a row
carrying a removal entry read beside them or not. `duplicates` and `conflicted` count
every entry whatever peer decided it: the entry's stored row shows that reader its
`status`, or `memory.proposals` its flag. The row keeps only the labels of the rows it
wrote, so its writer is served it whatever removals the writer holds later.

The two label scopes stand for the two times: `WRITER` is the writer's at the write, when
the peer's entry stands (nothing unheld), and `READER` another reader's at list time, once
the entry lapsed and that reader does not hold it (`unheld`).
"""

from __future__ import annotations

import dataclasses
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
from server.memory.app.bulk_verdicts import BulkVerdictPlan, apply_bulk_verdicts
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

# Per verdict: the near entry's value, the peer's columns and the batch's run.
_CASES: dict[str, tuple[str, dict[str, Any], str]] = {
    "merge": ("The deploy window is Friday", {"value": "The deploy window is Friday"}, "-"),
    "rejected": (
        "The deploy window is Friday",
        {"value": "The deploy window is Tuesday", "dist": 0.01, "pinned": 1},
        "-",
    ),
    # A run's restatement of a row written outside it is stored as the run's duplicate.
    "duplicate": ("The deploy window is Friday", {"value": "The deploy window is Friday"}, "run-7"),
    "conflict": (
        "PR 1 is about the merge join",
        {"value": "PR 1 has a bug in the hash join", "dist": 0.08},
        "-",
    ),
}


# The verdicts no stored row shows, which the audit row names only when the rows every
# reader reads reach them alone, and those it counts whatever decided them.
_WITHHELD, _COUNTED = ("merge", "rejected"), ("duplicate", "conflict")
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
) -> tuple[dict[str, Any], str, BulkVerdictPlan]:
    """The subject of the audit row of a batch of `keys`, the near entry's value `value`,
    judged as the batch path judges it, the verdict of the near entry's last result ('' when
    not sent), and the batch's plan."""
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
    return (emitted[0] if emitted else {}), near, plan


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


@pytest.mark.parametrize("verdict", _WITHHELD)
async def test_a_reader_is_served_the_batch_row_it_would_be_without_a_peer_hidden_from_it(
    monkeypatch: pytest.MonkeyPatch, gate: list[dict[str, Any]], verdict: str
) -> None:
    """Two worlds, a peer carrying a removal entry that stood at the write and lapsed for
    the reader since, and none: the reader is served the same audit row in both, an entry
    the peer kept from landing as one never sent. Fails when the row names a merge or a
    refusal reached on that peer (`merged`, `rejected_pinned`); its writer is served it
    either way."""
    value, columns, run_id = _CASES[verdict]
    gate[:] = [_peer(**columns)]
    hidden, met, _ = await _batch(monkeypatch, (OTHER, NEAR), value, run_id)
    assert met == verdict
    gate[:] = []
    missing, _, _ = await _batch(monkeypatch, (OTHER,), value, run_id)
    assert await _served(monkeypatch, READER, hidden) == await _served(monkeypatch, READER, missing)
    assert (await _served(monkeypatch, WRITER, hidden))[0]


@pytest.mark.parametrize("verdict", _COUNTED)
async def test_a_duplicate_or_a_conflict_beside_a_hidden_peer_is_counted_as_its_row_shows_it(
    monkeypatch: pytest.MonkeyPatch, gate: list[dict[str, Any]], verdict: str
) -> None:
    """An entry a peer carrying a removal entry made a duplicate or a conflict lands with
    that verdict on its own row, whose `status` its readers are served, so the audit row
    counts it as a batch beside a peer every reader reads does. Fails when the count
    leaves out an entry its stored row shows."""
    value, columns, run_id = _CASES[verdict]
    gate[:] = [_peer(**columns)]
    subject, met, plan = await _batch(monkeypatch, (OTHER, NEAR), value, run_id)
    assert met == verdict
    (row,) = [r for r in plan.memory_rows if r["memory_key"] == NEAR]
    if verdict == "duplicate":
        assert (row["status"], row["duplicate_of"]) == ("duplicate", "p1")
    else:
        assert plan.conflict_marks == [(row["memory_id"], ["p1"])]
    assert _named(subject) == _expected(verdict)
    assert (await _served(monkeypatch, READER, subject))[0]


@pytest.mark.parametrize("verdict", list(_CASES))
async def test_a_verdict_beside_a_row_every_reader_reads_is_named(
    monkeypatch: pytest.MonkeyPatch, gate: list[dict[str, Any]], verdict: str
) -> None:
    """Fails when the batch row stops naming a verdict reached on a peer that carries no
    label, which every reader of the namespace is served."""
    value, columns, run_id = _CASES[verdict]
    gate[:] = [_peer(**columns, reach_removed=[])]
    subject, met, _ = await _batch(monkeypatch, (OTHER, NEAR), value, run_id)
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
    """Two worlds, a row carrying a removal entry that lapsed for the reader since the
    write, read beside the unlabelled peer that decides the near entry's verdict, and none:
    the reader is served the same audit row in both, naming the verdict, for the near entry
    sent once and twice. Fails when a row read beside the peer, which decides nothing,
    takes the entry out of the row."""
    value, columns, run_id = _CASES[verdict]
    keys = (OTHER, *[NEAR] * sent)
    gate[:] = [_peer(**columns, reach_removed=[]), _peer(**_BESIDE)]
    beside, met, _ = await _batch(monkeypatch, keys, value, run_id)
    assert met == verdict
    gate[:] = [_peer(**columns, reach_removed=[])]
    alone, _, _ = await _batch(monkeypatch, keys, value, run_id)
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


@pytest.mark.parametrize(
    ("unlabelled", "named"),
    [(None, True), ("merge", True), ("clear", False)],
    ids=["plain", "same_alone", "apart"],
)
def test_a_repeat_of_a_merged_entry_is_named_as_its_entry_is(
    unlabelled: str | None, named: bool
) -> None:
    """A repeat of a merged entry (`_copy_verdict`) is named in the audit row when the rows
    every reader reads reach the merge alone, and left out with the entry when a peer
    carrying a removal entry decided it. Fails when the repeat is named while its entry is
    not, or the reverse."""
    row = {"memory_key": "m", "memory_id": "id-m", "memory_type": "semantic", "tags": []}
    result = _BulkSetResult(memory_key="m", version=1)
    merge = {"existing_memory_id": "p1", "existing_namespace": NAMESPACE}
    plan = apply_bulk_verdicts(
        [row],
        [{"memory_key": "m"}],
        [0],
        [result],
        {0: _result("merge", unlabelled=unlabelled, **merge)},
        stale_rows=set(),
        landed_rows={id(row)},
    )
    merged = _Step(result=result, entry=None, row=row)
    repeat = _BulkSetResult(memory_key="m", version=1)
    _copy_verdict(NS(restated=[]), plan, _Step(result=repeat, entry=None, row={}, repeats=merged))
    assert plan.merged == ["m", "m"]
    assert plan.audited_merged == (["m", "m"] if named else [])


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
    assert (plan.merged, plan.audited_merged) == (["k", "j", "k"], ["k", "j"])


# The peers of the cases settled after the insert: L carries a removal entry that lapsed
# for the reader since the write, P carries none.
_L = ConflictPeer(memory_id="L", memory_key="l", similarity=0.9, pinned=False, canonical="")
_P = ConflictPeer(memory_id="P", memory_key="p", similarity=0.9, pinned=False, canonical="")


def _verdict(verdict: str, *peers: ConflictPeer, alone: ConflictResult | None = None) -> Any:
    refined = list(peers) if verdict == "refines" else []
    return ConflictResult(
        verdict=verdict, peers=list(peers), refined_peers=refined, unlabelled=alone
    )


async def _settled_subject(
    monkeypatch: pytest.MonkeyPatch,
    checked: dict[str, Any],
    *,
    flagged: set[str],
    outranks: frozenset[str] = frozenset({"L"}),
) -> tuple[dict[str, Any], set[str]]:
    """The audit row's subject of a batch of the entries of `checked` (key -> its verdict)
    once its verdicts settle after the insert (`bulk_set._bulk_settle_verdicts`), and the
    keys of the rows the settle left `conflicted`: the retirement of a peer that `outranks`
    names is refused and flags the entry's row, any other peer retires, and a conflict mark
    lands, flagging the entry's row, while one of its peers is live. `flagged`: the rows
    the batch's same-key supersession or outranked pairs flagged before."""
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
            if peer.memory_id in outranks:
                refused.append(peer.memory_id)
                k["flagged"].add(new_memory_id)
            else:
                retired.add(peer.memory_id)

    marked: set[str] = set()

    async def mark_peers_conflicted(*, new_memory_id: str, peer_ids: list[str], **_k: Any) -> str:
        if not set(peer_ids) - retired:
            return "clear"
        marked.add(new_memory_id)
        return "conflict"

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
    return emitted[0], {state.key_of[i] for i in state.flagged | marked}


@pytest.mark.parametrize("flagged_before", [False, True], ids=["refusal", "flagged_before"])
async def test_a_refused_retirement_of_a_hidden_row_is_counted_as_the_flag_it_leaves(
    monkeypatch: pytest.MonkeyPatch, flagged_before: bool
) -> None:
    """A substitution of L and P, L outranking the new row: L's refused retirement flags
    the entry's row `conflicted`, whose `status` its readers are served, so the audit row
    counts the entry, as it counts one flagged before the retirements. Fails when the
    count leaves out a row the settle flagged."""
    before = {f"id-{NEAR}"} if flagged_before else set()
    subject, flagged = await _settled_subject(
        monkeypatch,
        {NEAR: _verdict("refines", _L, _P, alone=_verdict("refines", _P))},
        flagged=before,
    )
    assert flagged == {NEAR}
    assert subject["conflicted"] == 1
    assert (await _served(monkeypatch, READER, subject))[0]


async def test_a_conflict_mark_held_on_a_hidden_row_alone_is_counted_as_the_mark_it_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry in conflict with L and P while another entry of the batch retires P: the
    mark holds on L alone and flags the entry's row `conflicted`, whose `status` its
    readers are served, so the audit row counts the entry; without L the mark finds no
    live peer and the entry is clear and not counted. Fails when the count leaves out a
    row the mark flagged, or counts one it left clear."""
    other = _verdict("refines", _P)
    hidden, flagged = await _settled_subject(
        monkeypatch,
        {OTHER: other, NEAR: _verdict("conflict", _L, _P, alone=_verdict("conflict", _P))},
        flagged=set(),
    )
    missing, cleared = await _settled_subject(
        monkeypatch, {OTHER: other, NEAR: _verdict("conflict", _P)}, flagged=set()
    )
    assert (flagged, hidden["conflicted"]) == ({NEAR}, 1)
    assert (cleared, missing["conflicted"]) == (set(), 0)


async def _check(
    rows: list[dict[str, Any]], *, batch: bool = True, verdict: str = "conflict"
) -> ConflictResult:
    """The near entry's check, judging the value and run of the case of `verdict` against
    `rows`, as a batch's check (`batch`) or a point write's."""
    value, _columns, run_id = _CASES[verdict]
    return await cf.check_on_commit(
        unlabelled_verdict=batch,
        org=ORG,
        namespace=NAMESPACE,
        agent="ag",
        memory_type="semantic",
        memory_key=NEAR,
        new_value=value,
        new_run_id=run_id,
        new_embedding=[0.1, 0.2, 0.3],
        new_user_id="-",
        candidate_rows=rows,
        write_scope=EVERYWHERE_KEY,
    )


@pytest.mark.parametrize(
    "fails", ["", "threshold", "policy"], ids=["reads", "no_threshold", "no_policy"]
)
@pytest.mark.parametrize("verdict", list(_CASES))
async def test_a_batch_check_acts_on_the_verdict_a_point_write_check_reaches(
    monkeypatch: pytest.MonkeyPatch, gate: list[dict[str, Any]], verdict: str, fails: str
) -> None:
    """A batch's check beside a peer carrying a removal entry, handed no policy and no
    duplicate threshold, returns what the same check without `unlabelled_verdict` returns,
    `unlabelled` aside, or fails as it fails: with both reads answering, with the
    threshold's read failing (each verdict reads it only where its duplicate step needs
    it) and with the policy's read failing. Fails when the reads the second verdict needs
    change the verdict the batch acts on."""

    async def fail(*a: Any, **k: Any) -> Any:
        raise RuntimeError("read failed")

    if fails == "threshold":
        monkeypatch.setattr(cf, "_resolve_duplicate_threshold", fail)
    elif fails == "policy":
        monkeypatch.setattr(cf, "namespace_conflict_policy", fail)
    outcomes: list[Any] = []
    for batch in (False, True):
        try:
            result = await _check([_peer(**_CASES[verdict][1])], batch=batch, verdict=verdict)
        except RuntimeError as e:
            outcomes.append(repr(e))
        else:
            outcomes.append(dataclasses.replace(result, unlabelled=None))
    assert outcomes[0] == outcomes[1]
    if verdict in ("merge", "duplicate"):  # decided before the threshold is needed
        assert outcomes[1].verdict == verdict


@pytest.mark.parametrize(
    ("row", "labelled"),
    [({}, False), ({"reach_removed": [REMOVAL]}, True)],
    ids=["plain", "removal"],
)
async def test_a_verdict_carries_the_one_the_rows_every_reader_reads_reach_alone(
    gate: list[dict[str, Any]], row: dict[str, Any], labelled: bool
) -> None:
    """Fails when a batch's check loses the verdict its unlabelled rows reach alone once it
    read a row that carries a removal entry standing at the write, the only place a batch
    learns it, or carries one when it read no such row, or when a point write's check,
    which nothing reads it for, reaches it."""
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


async def test_a_postgres_head_reaches_the_check_with_its_standing_removal(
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


async def test_a_conflict_held_on_a_peer_every_reader_reads_is_counted_beside_a_hidden_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds, an entry in conflict with L and P, P left live, and with P alone: the
    mark holds on P in both, and the reader is served the same audit row, counting the
    entry. Fails when L, read beside P, takes the entry out of the count."""
    hidden, _ = await _settled_subject(
        monkeypatch,
        {NEAR: _verdict("conflict", _L, _P, alone=_verdict("conflict", _P))},
        flagged=set(),
    )
    missing, _ = await _settled_subject(
        monkeypatch, {NEAR: _verdict("conflict", _P)}, flagged=set()
    )
    assert hidden["conflicted"] == missing["conflicted"] == 1
    assert await _served(monkeypatch, READER, hidden) == await _served(monkeypatch, READER, missing)


async def test_a_refused_retirement_of_a_peer_every_reader_reads_is_counted_beside_a_hidden_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds, a substitution of L and P where P outranks the new row and L does not,
    and one of P alone: P's refused retirement flags the entry's row in both, and the
    reader is served the same audit row, counting the entry. Fails when L, retired beside
    P, takes the entry out of the count."""
    p_outranks = frozenset({_P.memory_id})
    hidden, _ = await _settled_subject(
        monkeypatch,
        {NEAR: _verdict("refines", _L, _P, alone=_verdict("refines", _P))},
        flagged=set(),
        outranks=p_outranks,
    )
    missing, _ = await _settled_subject(
        monkeypatch, {NEAR: _verdict("refines", _P)}, flagged=set(), outranks=p_outranks
    )
    assert hidden["conflicted"] == missing["conflicted"] == 1
    assert await _served(monkeypatch, READER, hidden) == await _served(monkeypatch, READER, missing)
