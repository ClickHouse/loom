"""A Postgres commit judges its gap beside the rows its write's verdict was reached against
(`conflicts._peer_label`, `label_scope.beside_write`).

A revision the gap holds that the write's label scope leaves out (a row carrying a removal
entry whose rule lapsed, whether the writer holds it or not, or a shadow row of another
label set) is no peer of the write: the verdict reached again over the gap leaves it out
(`pg_admission.absorb`). So it sends the write back no more than a missing row does: no
`VerdictStale` round, no peer read anew, no batch started over, no measure on ClickHouse's
copy. Each test compares the world that holds such a revision with the one that does not.
A gap row is judged by the rule stage B judges a head by (`conflicts.admits_peer`), the
writer's own rows of a set read on those rows alone included. The fake commit models only
the gap check's verdict: a real commit reads the gap of each namespace whose generation
moved, which every commit advances, hidden or not, and counts every commit toward the gap's
length limit (`LOOM_PG_ADMISSION_GAP_ROWS`).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.core.per_item_scope import Rows
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import conflicts as cf
from server.memory.app import pg_admission, set_commit
from server.memory.domain.fact_scope import EVERYWHERE_KEY
from server.memory.store import pg_memory
from server.memory.store.rows import identity_key
from tests.unit.test_write_verdict_readable_peers import LAPSED, NS, STANDING, _install

SHADOW = naming.shadow_of(NS)
OWN_SET, OTHER_SET = 7, 9
CAPTURED = {("o", NS): 10, ("o", SHADOW): 4}
NEAR, FAR = [1.0, 0.0], [0.0, 1.0]


def _reads(monkeypatch: pytest.MonkeyPatch, *, holds: bool, sets: tuple[int, ...] = ()) -> None:
    """The scope of a writer the gate admits to the lapsed entry's namespace (`holds`) or
    not, that reads the label sets `sets` of the target's shadow."""
    _install(monkeypatch, holds=holds)
    removals = label_scope._loader
    assert removals is not None

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        scope = await removals(org, targets)
        return replace(scope, shadows={SHADOW: sets}) if sets else scope

    monkeypatch.setattr(label_scope, "_loader", load)


def _rev(
    key: str,
    *,
    removed: str = "",
    namespace: str = NS,
    label_set_id: int = 0,
    vector: list[float] = NEAR,
    **kw: Any,
) -> dict[str, Any]:
    """A revision committed in the gap: live, of the write's type, at `vector` on this
    process's copy, carrying `removed` and stored with `label_set_id` under `namespace`."""
    row: dict[str, Any] = {
        "org": "o",
        "namespace": namespace,
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": str(uuid.uuid4()),
        "memory_type": "semantic",
        "version": 3,
        "seq": 11,
        "status": "active",
        "value": f"v {key}",
        "tombstoned_at": None,
        "pinned": 0,
        "sensitivity": "",
        "redacted_at": None,
        "tags": [],
        "label_set_id": label_set_id,
        "reach_removed": [removed] if removed else [],
        **kw,
    }
    pg_admission.remember(identity_key(row), int(row["version"]), vector)
    return row


def _peer(row: dict[str, Any]) -> dict[str, Any]:
    """`row` as the verdict read it, one of its peers."""
    from server.memory.app.conflicts import peer_row

    return {**peer_row(row), "dist": 0.1}


def _peer_key(peer: dict[str, Any]) -> tuple[str, str]:
    """A peer's name and key: a kept version under the shadow and the target row it keeps
    share the key."""
    return str(peer["namespace"]), str(peer["memory_key"])


async def _set(
    monkeypatch: pytest.MonkeyPatch,
    gap: list[dict[str, Any]] | None,
    *,
    peers: Sequence[dict[str, Any]] = (),
    label_set_id: int = 0,
    policy_moved: bool = False,
) -> tuple[str, list[str], list[tuple[str, str]] | None]:
    """What a semantic `memory.set`'s commit does when `gap` was committed since its
    verdict's generations (None: nothing was, they did not move), or first a policy
    generation moved (`policy_moved`): its outcome, the steps it took and the names and keys
    of the peers its next verdict is reached on (None: read anew)."""
    seen: list[str] = []
    moved = {s: 12 for s in {("o", str(r["namespace"])) for r in gap or ()}}

    async def commit(_rows: Any, *, admission: Any, **_k: Any) -> str:
        seen.append("commit")
        if policy_moved and seen.count("commit") == 1:
            raise pg_memory.AdmissionMoved({("o", "*"): 1})
        if gap is not None and not admission.gap_check(gap):
            raise pg_memory.AdmissionMoved(moved)
        return "committed"

    async def since(org: str, ns: str, after: int, through: int) -> list[dict[str, Any]]:
        seen.append(f"gap of {ns}")
        return [r for r in gap or () if r["namespace"] == ns]

    async def measure(_o: str, _n: str, _t: int, rows: list[Any], **_k: Any) -> list[Any]:
        seen.append("measure " + ",".join(sorted(str(r["memory_key"]) for r in rows)))
        return [NEAR for _ in rows]

    monkeypatch.setattr(set_commit.pg_publish, "commit", commit)
    monkeypatch.setattr(pg_memory, "revisions_since", since)
    monkeypatch.setattr(pg_admission, "_measure", measure)
    monkeypatch.setattr(set_commit, "_label_set_id", lambda _w: label_set_id)
    stored_in = SHADOW if label_set_id else NS
    row = {**_rev("mine", namespace=stored_in), "version": 8}
    w = set_commit._SetWrite(
        input=MemorySetInput(org="o", namespace=NS, agent="a", memory_key="mine", value="v"),
        version=8,
        retyped_from="",
        existing=None,
        expires_at=None,
        memory_row=row,
        generations={s: g for s, g in CAPTURED.items() if s[1] in (NS, stored_in)},
        peer_rows=list(peers),
        admission_deadline=time.monotonic() + 5,
        embedding=NEAR,
        max_distance=0.3,
    )
    try:
        outcome = await set_commit.commit_set_rows(w, [row], 0, semantic=True)
    except set_commit.VerdictStale:
        outcome = "sent back to its verdict"
    except pg_memory.HeadMoved:
        outcome = "restarted from its guards"
    keys = None if w.peer_rows is None else sorted(map(_peer_key, w.peer_rows))
    return outcome, seen, keys


@pytest.mark.parametrize("holds", [True, False], ids=["holder", "non-holder"])
async def test_a_set_is_sent_back_by_no_gap_revision_whose_removal_lapsed(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """Fails when a revision near the write that carries a lapsed entry, which no verdict
    weighs, sends a `memory.set` back to its verdict for another round."""
    _reads(monkeypatch, holds=holds)
    hidden = await _set(monkeypatch, [_rev("near", removed=LAPSED)])
    assert hidden == await _set(monkeypatch, None)
    assert hidden == ("committed", ["commit"], [])


async def test_a_labelled_set_is_sent_back_by_no_gap_row_of_another_label_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a labelled `memory.set` is sent back by a shadow row of another label
    set near it, which its verdict does not weigh even where its writer reads that set:
    its peers would be read anew."""
    _reads(monkeypatch, holds=True, sets=(OWN_SET, OTHER_SET))
    other = _rev("near", namespace=SHADOW, label_set_id=OTHER_SET)
    hidden = await _set(monkeypatch, [other], label_set_id=OWN_SET)
    assert hidden == await _set(monkeypatch, None, label_set_id=OWN_SET)
    assert hidden == ("committed", ["commit"], [])
    # A row of its own set near it is a peer: its peers are read anew.
    own = _rev("near", namespace=SHADOW, label_set_id=OWN_SET)
    assert await _set(monkeypatch, [own], label_set_id=OWN_SET) == (
        "sent back to its verdict",
        ["commit", f"gap of {NS}", f"gap of {SHADOW}"],
        None,
    )


async def test_a_hidden_shadow_revision_beside_a_readable_one_costs_a_labelled_set_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shadow row of another label set, committed beside a readable revision of
    the target near a labelled `memory.set`, has the write read its peers anew where without
    it the revision joins them: the statements the write sends and the peers its next verdict
    is reached on depend on a row its readers are not served."""
    _reads(monkeypatch, holds=True, sets=(OWN_SET, OTHER_SET))
    near = _rev("near", removed=STANDING)
    other = _rev("other", namespace=SHADOW, label_set_id=OTHER_SET)
    hidden = await _set(monkeypatch, [near, other], label_set_id=OWN_SET)
    assert hidden == await _set(monkeypatch, [near], label_set_id=OWN_SET)
    assert hidden == (
        "sent back to its verdict",
        ["commit", f"gap of {NS}", f"gap of {SHADOW}", "measure near"],
        [(NS, "near")],
    )


async def test_a_revision_into_another_set_of_a_shadow_peer_sends_a_labelled_set_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peer read under the shadow, in the write's own set, whose key takes a revision of
    another set there is no longer served to the write's readers: the write is sent back
    and reads its peers anew, by the steps the peer's delete takes."""
    _reads(monkeypatch, holds=True, sets=(OWN_SET, OTHER_SET))
    peer = _rev("deploy_day", namespace=SHADOW, label_set_id=OWN_SET, vector=FAR)
    moved = {**peer, "version": 4, "seq": 12, "label_set_id": OTHER_SET}
    deleted = {**peer, "version": 4, "seq": 12, "tombstoned_at": "2026-01-02 03:04:05"}
    out = await _set(monkeypatch, [moved], peers=[_peer(peer)], label_set_id=OWN_SET)
    assert out == await _set(monkeypatch, [deleted], peers=[_peer(peer)], label_set_id=OWN_SET)
    assert out == ("sent back to its verdict", ["commit", f"gap of {NS}", f"gap of {SHADOW}"], None)


def _check(label: LabelScope) -> Any:
    return pg_admission.set_gap_check(
        memory_type="semantic",
        memory_key="mine",
        embedding=NEAR,
        reach=0.3,
        peers=[],
        user_id="-",
        write_scope=EVERYWHERE_KEY,
        label=label,
    )


async def _stage_b(
    monkeypatch: pytest.MonkeyPatch, heads: list[dict[str, Any]], label: LabelScope
) -> list[str]:
    """The keys of `heads` that stage B's read of the Postgres heads keeps as peers."""

    async def by_keys(keys: list[tuple[str, ...]], **_: Any) -> dict[Any, Any]:
        return {identity_key(h): h for h in heads}

    monkeypatch.setattr(pg_memory, "heads_by_keys", by_keys)
    read = await cf._peer_heads({"org": "o", "mt": "semantic"}, heads, label)
    return sorted(str(p["memory_key"]) for p in read)


@pytest.mark.parametrize("mode", ["own_only", "own_per_item"])
async def test_a_gap_keeps_the_writers_own_rows_that_stage_b_keeps(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Fails when a labelled write's gap check rules out a near row of its own set that its
    writer wrote, which stage B keeps (`conflicts._peer_heads`): the writer's own rows of a
    set the request reads on those rows alone, or under `own` of a set that carries items.
    The write would commit without weighing a row a fresh verdict weighs."""
    actor = "writer-actor"
    if mode == "own_only":
        scope = LabelScope(targets=(NS,), own_only={SHADOW: frozenset({OWN_SET})}, own_actor=actor)
        ceiling = Rows.ADMITTED
    else:
        scope = LabelScope(
            targets=(NS,),
            shadows={SHADOW: (OWN_SET,)},
            per_item={SHADOW: frozenset({OWN_SET})},
            own_actor=actor,
        )
        ceiling = Rows.OWN
    label = label_scope.beside_write(scope, OWN_SET)
    mine = _rev("mine_near", namespace=SHADOW, label_set_id=OWN_SET, actor=actor)
    theirs = _rev("their_near", namespace=SHADOW, label_set_id=OWN_SET, actor="another")
    with label_scope.per_item_ceiling(ceiling):
        assert await _stage_b(monkeypatch, [mine, theirs], label) == ["mine_near"]
        check = _check(label)
        assert not check([mine])
        assert check([theirs])


async def test_a_key_whose_newest_gap_revision_is_hidden_is_no_peer_as_in_stage_b(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key whose newest gap revision carries a lapsed entry over an older readable one near
    the write is no peer: its head is the hidden revision, which stage B leaves out too."""
    _reads(monkeypatch, holds=True)
    label = await pg_admission.peer_scope("o", NS, 0)
    older = _rev("near")
    newer = {**older, "version": 4, "seq": 12, "reach_removed": [LAPSED]}
    assert await _stage_b(monkeypatch, [newer], label) == []
    assert _check(label)([older, newer])
    assert not _check(label)([older])


async def test_a_version_under_the_other_name_of_a_peers_memory_is_no_change_to_that_peer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a labelled `memory.set` is sent back by a person's kept version of one of
    its peers, which keeps the peer's `memory_id` under the derived shadow in a set the write
    is not judged beside: the peer under the target is unchanged."""
    _reads(monkeypatch, holds=True, sets=(OWN_SET, OTHER_SET))
    shared = _rev("deploy_day", vector=FAR)
    kept = _rev("deploy_day", namespace=SHADOW, label_set_id=OTHER_SET, vector=FAR)
    kept["memory_id"] = shared["memory_id"]
    peers = [_peer(shared)]
    hidden = await _set(monkeypatch, [kept], peers=peers, label_set_id=OWN_SET)
    assert hidden == await _set(monkeypatch, None, peers=peers, label_set_id=OWN_SET)
    assert hidden == ("committed", ["commit"], [(NS, "deploy_day")])


async def test_a_change_to_a_target_peer_keeps_the_kept_version_peer_under_the_shadow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a change to a peer under the target drops, from the peers the next verdict
    is reached on, the person's kept version of that memory under the shadow, in the write's
    own set: it is unchanged and still read, and a fresh peer read weighs it. The target's
    revision moves out of reach, so the kept version is the one peer left at that key."""
    _reads(monkeypatch, holds=True, sets=(OWN_SET, OTHER_SET))
    shared = _rev("deploy_day", vector=FAR)
    kept = _rev("deploy_day", namespace=SHADOW, label_set_id=OWN_SET, vector=FAR)
    kept["memory_id"] = shared["memory_id"]
    changed = _rev("deploy_day", vector=FAR, version=4, seq=12, memory_id=shared["memory_id"])
    peers = [_peer(shared), _peer(kept)]
    out = await _set(monkeypatch, [changed], peers=peers, label_set_id=OWN_SET)
    assert out == (
        "sent back to its verdict",
        ["commit", f"gap of {NS}", f"gap of {SHADOW}"],
        [(SHADOW, "deploy_day")],
    )


@pytest.mark.parametrize("holds", [True, False], ids=["holder", "non-holder"])
async def test_a_hidden_revision_of_a_peer_sends_a_set_back_as_its_delete_does(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """A revision of one of the verdict's peers that carries a lapsed entry still sends the
    write back: the peer is no longer served to the write's readers, as if it were deleted,
    and the next verdict is reached without it in both worlds, by the same steps."""
    _reads(monkeypatch, holds=holds)
    peer = _rev("deploy_day", vector=FAR)
    hidden = {**peer, "version": 4, "seq": 12, "reach_removed": [LAPSED]}
    deleted = {**peer, "version": 4, "seq": 12, "tombstoned_at": "2026-01-02 03:04:05"}
    out = await _set(monkeypatch, [hidden], peers=[_peer(peer)])
    assert out == await _set(monkeypatch, [deleted], peers=[_peer(peer)])
    assert out == ("sent back to its verdict", ["commit", f"gap of {NS}"], [])


@pytest.mark.parametrize("removed", ["", STANDING], ids=["no-entry", "standing-entry"])
async def test_a_readable_gap_revision_near_a_set_still_sends_it_back(
    monkeypatch: pytest.MonkeyPatch, removed: str
) -> None:
    """A revision every reader of the namespace is served, near the write, is weighed by the
    next verdict: the gap check sends the write back and `absorb` adds it to its peers."""
    _reads(monkeypatch, holds=False)
    out = await _set(monkeypatch, [_rev("near", removed=removed)])
    assert out == (
        "sent back to its verdict",
        ["commit", f"gap of {NS}", "measure near"],
        [(NS, "near")],
    )


# --- memory.bulk_set ------------------------------------------------------------------


async def _batch(
    monkeypatch: pytest.MonkeyPatch, gap: list[dict[str, Any]] | None, *, policy_moved: bool = False
) -> tuple[str, list[str]]:
    """What a batch's commit does when `gap` was committed since its verdicts' generations
    (None: nothing was), or first a policy generation moved (`policy_moved`): its outcome
    and the steps it took."""
    from server.memory.app import bulk_set

    seen: list[str] = []

    async def commit(_rows: Any, *, admission: Any, **_k: Any) -> Any:
        seen.append("commit")
        if policy_moved and seen.count("commit") == 1:
            raise pg_memory.AdmissionMoved({("o", "*"): 1})
        moved = gap is not None and admission.generations[("o", NS)] != 12
        if moved and not admission.gap_check(gap):
            raise pg_memory.AdmissionMoved({("o", NS): 12})
        return "committed"

    async def since(org: str, ns: str, after: int, through: int) -> list[dict[str, Any]]:
        seen.append(f"gap of {ns}")
        return list(gap or ())

    async def measure(_o: str, _n: str, _t: int, rows: list[Any], **_k: Any) -> list[Any]:
        seen.append("measure " + ",".join(sorted(str(r["memory_key"]) for r in rows)))
        return [NEAR for _ in rows]

    monkeypatch.setattr(pg_memory, "revisions_since", since)
    monkeypatch.setattr(pg_admission, "_measure", measure)
    monkeypatch.setattr(bulk_set.pg_publish, "commit", commit)
    state = SimpleNamespace(
        strict_append=False,
        memory_rows=[_rev("mine", content_sha256="a")],
        embedding_rows=[],
        existing_rows={},
        existing_sha={},
        deleted_heads={},
        generations={("o", NS): 10},
        peer_ids=set(),
        retry=SimpleNamespace(start=lambda: time.monotonic() + 5, passed=lambda: False),
    )
    entry = pg_admission.BatchEntry("semantic", "mine", NEAR, 0.3, EVERYWHERE_KEY)
    try:
        await bulk_set._commit_batch(state, {}, [entry])
    except pg_memory.AdmissionMoved:
        return "started over", seen
    except pg_memory.HeadMoved:
        return "restarted from its guards", seen
    return "committed", seen


@pytest.mark.parametrize("holds", [True, False], ids=["holder", "non-holder"])
async def test_a_batch_starts_over_for_no_gap_revision_whose_removal_lapsed(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """Fails when a revision near an entry that carries a lapsed entry, which no verdict of
    the batch weighs, is measured on ClickHouse's copy and starts the batch over."""
    _reads(monkeypatch, holds=holds)
    hidden = await _batch(monkeypatch, [_rev("near", removed=LAPSED)])
    assert hidden == await _batch(monkeypatch, None)
    assert hidden == ("committed", ["commit"])


async def test_a_readable_gap_revision_near_an_entry_still_starts_the_batch_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _reads(monkeypatch, holds=False)
    assert await _batch(monkeypatch, [_rev("near", removed=STANDING)]) == (
        "started over",
        ["commit", f"gap of {NS}", "measure near"],
    )


async def test_a_policy_move_at_commit_restarts_a_set_and_a_batch_before_any_gap_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a policy generation that moved since the capture (a blacklist or access
    change) reaches `absorb` or `gap_is_clear`, which read the gap of a namespace alone and
    would judge the write again at the policy it was checked under: both callers restart
    the write from its guards first (`restart_on_policy`), with no gap read."""
    _reads(monkeypatch, holds=False)
    assert await _set(monkeypatch, None, policy_moved=True) == (
        "restarted from its guards",
        ["commit"],
        [],
    )
    assert await _batch(monkeypatch, None, policy_moved=True) == (
        "restarted from its guards",
        ["commit"],
    )
