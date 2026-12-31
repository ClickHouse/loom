"""A `memory.bulk_set` audit row names no verdict an entry met beside a row some reader of
the namespace may not read.

The batch path writes only unlabelled rows, and its conflict check reads the rows the
writer's label scope admits (`label_scope.beside_write`): among them a row of the target
that carries a removal, which a reader that lacks a lapsed entry of it is not served. The
batch's one audit row is filed under the namespace, where that reader lists it. So an entry
whose verdict was reached on such a row (`ConflictResult.read_labelled`) is named in
neither `merged` nor `rejected_pinned` and counted in neither `duplicates` nor
`conflicted`: a reader is served the row a batch would leave without that peer, an entry
the peer kept from landing named as one never sent. The row keeps only the labels of the
rows it wrote, so its writer is served it whatever removals the writer holds later.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.core import audit_label, label_scope
from server.core.label_scope import LabelScope
from server.memory.app import bulk_set
from server.memory.app import conflicts as cf
from server.memory.app.bulk_verdicts import apply_bulk_verdicts
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.store import conflict_candidates
from server.observability import audit

ORG, NAMESPACE = "o", "n"
REMOVAL = "finance#0:default_label"
# The writer holds the removal's lapsed entry; another reader of the namespace does not.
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


def _peer(**columns: Any) -> dict[str, Any]:
    """A stored row of the namespace as the peer read returns it, carrying the removal."""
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
            return [dict(p) for p in self.peers]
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
    return peers


async def _batch(
    monkeypatch: pytest.MonkeyPatch, keys: tuple[str, ...], value: str, run_id: str
) -> tuple[dict[str, Any], str]:
    """The subject of the audit row of a batch of `keys`, the near entry's value `value`,
    judged as the batch path judges it, and the near entry's verdict ('' when not sent)."""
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
    near = next((r.conflict_verdict for r in results if r.memory_key == NEAR), "")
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
    """Two worlds, a peer that carries a removal the reader lacks and none: the reader is
    served the same audit row in both, an entry that lands beside the peer as one that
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
    named = {
        "merged": subject["merged"],
        "rejected_pinned": subject["rejected_pinned"],
        "duplicates": subject["duplicates"],
        "conflicted": subject["conflicted"],
    }
    expected = {"merged": [], "rejected_pinned": [], "duplicates": 0, "conflicted": 0}
    field = {"merge": "merged", "rejected": "rejected_pinned"}.get(verdict)
    if field:
        expected[field] = [NEAR]
    else:
        expected[{"duplicate": "duplicates", "conflict": "conflicted"}[verdict]] = 1
    assert named == expected
    assert (await _served(monkeypatch, READER, subject))[0]


@pytest.mark.parametrize(
    ("row", "labelled"),
    [
        ({}, False),
        ({"reach_removed": [REMOVAL]}, True),
        ({"namespace": f"{NAMESPACE}~derived", "label_set_id": 7}, True),
    ],
    ids=["plain", "removal", "shadow"],
)
async def test_a_verdict_says_whether_a_row_it_was_reached_on_carries_a_label(
    gate: list[dict[str, Any]], row: dict[str, Any], labelled: bool
) -> None:
    """Fails when the check's answer loses whether a peer it read carries a label
    (`audit_label.label_of`), the only place a batch learns it."""
    peer = {**_peer(value="PR 1 has a bug in the hash join", dist=0.08), "reach_removed": []}
    result = await cf.check_on_commit(
        org=ORG,
        namespace=NAMESPACE,
        agent="ag",
        memory_type="semantic",
        memory_key=NEAR,
        new_value="PR 1 is about the merge join",
        new_embedding=[0.1, 0.2, 0.3],
        new_user_id="-",
        candidate_rows=[{**peer, **row}],
        write_scope=EVERYWHERE_KEY,
    )
    assert result.verdict == "conflict"
    assert result.read_labelled is labelled


def test_every_peer_read_keeps_the_removals_its_rows_carry() -> None:
    """The peer statements read each row's `reach_removed`, and a Postgres head keeps it on
    its way to the check. Fails when one stops reading it: a peer that carries a removal
    would read as one every reader of the namespace is served."""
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
