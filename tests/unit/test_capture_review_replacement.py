"""A capture over a key that holds a fact waits beside it, under a sibling key, and its
keep replaces its writer's old row: the sibling key (`sibling_key`, `base_key`), what a
keep does to each peer (`split_peers`), the move of an extraction's entries and facts
(`rekey_held`), the replacement mark of the bulk write (`_mark_replacements`), the keep
itself (`proposals.decide`, on clickhouse-local) and the listing's `replaces` and
`flagged_total` (`proposals_ops._name_replaced`)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_bulk import MemoryBulkSetInput, MemoryBulkSetOutput, _BulkSetEntry
from server.memory.api.models_proposals import MemoryProposal
from server.memory.app import bulk_set, capture_review, pipeline, proposals_ops
from server.memory.app.auto_resolution import KEPT_IN_REVIEW
from server.memory.app.bulk_rows import _BulkWriteState
from server.memory.app.bulk_verdicts import BulkVerdictPlan
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain import memory_stage
from server.memory.domain.capture_review import HOPS, base_key, sibling_key, split_peers
from server.memory.domain.extracted_facts import KEY_MAX_LEN
from server.observability import degradations
from tests.unit.principals import acting_as, principal
from tests.unit.proposal_caller import decide_as_caller, own_namespace
from tests.unit.test_proposal_decide import _Bench, _id, needs_clickhouse
from tests.unit.test_proposal_decide import bench as bench  # the fixture
from tests.unit.test_proposal_decide_own import desk as desk  # the fixture

WRITER = "process:sa:agent"
OTHER = "process:sa:other"
OLD, NEW = "Deploys run on Tuesdays.", "Deploys run on Wednesdays."
SIBLING = sibling_key("deploy_day", sha256_value(NEW))


# --- the sibling key ---------------------------------------------------------------------


def test_a_sibling_key_is_stable_and_keeps_within_the_key_length() -> None:
    """Fails when one text gets two siblings, when a sibling's suffix is kept on its own
    sibling, or when a long key's sibling passes the extractor's key length or loses
    its base key."""
    sha = sha256_value(NEW)
    assert SIBLING == f"deploy_day_r{sha[:6]}" == sibling_key("deploy_day", sha)
    assert base_key(SIBLING) == base_key("deploy_day") == "deploy_day"
    other = sha256_value(OLD)
    assert sibling_key(SIBLING, other) == f"deploy_day_r{other[:6]}"
    long_key = "k" * KEY_MAX_LEN
    long_sibling = sibling_key(long_key, sha)
    assert len(long_sibling) <= KEY_MAX_LEN
    assert base_key(long_sibling) == base_key(long_key)


# --- what a keep does to each peer -------------------------------------------------------


def _head(
    mid: str,
    key: str = "deploy_day",
    *,
    actor: str = WRITER,
    status: str = "active",
    superseded_by: str = "",
    **more: Any,
) -> SimpleNamespace:
    """A peer's current version, as `peer_heads` reads it."""
    fields = {"pinned": False, "lock_mode": "", "memory_type": "semantic", "agent": "a"}
    return SimpleNamespace(
        memory_id=mid,
        memory_key=key,
        actor=actor,
        status=status,
        superseded_by=superseded_by,
        **{**fields, **more},
    )


def _capture(*peers: str, key: str = SIBLING, actor: str = WRITER) -> dict[str, Any]:
    return {"memory_key": key, "actor": actor, "conflict_with": list(peers)}


def test_a_keep_replaces_only_its_writers_live_rows_under_its_base_key() -> None:
    """Fails when a keep would supersede another writer's row, a row under another key or
    a waiting one, or would not flag them."""
    heads = {
        h.memory_id: h
        for h in (
            _head("mine"),
            _head("theirs", actor=OTHER),
            _head("other_key", "standup_time"),
            _head("waiting", status="proposed"),
        )
    }
    gone, edit_only, flagged = split_peers(
        _capture("mine", "theirs", "other_key", "waiting", "deleted"), heads
    )
    assert [h.memory_id for h in gone] == ["mine"]
    assert edit_only == [] and flagged == ["theirs", "other_key", "waiting"]


def test_a_retired_peer_stands_for_the_row_that_replaced_it() -> None:
    """Fails when a sibling kept after another does not replace the first, when the end
    of a chain by another writer is flagged, or when a chain is followed past `HOPS`."""
    heads = {
        "held": _head("held", status="superseded", superseded_by="first"),
        "first": _head("first", SIBLING),
        "lost": _head("lost", status="superseded", superseded_by="theirs"),
        "theirs": _head("theirs", actor=OTHER),
        "dead_end": _head("dead_end", status="superseded"),
    }
    gone, _, flagged = split_peers(_capture("held", "lost", "dead_end"), heads)
    assert [h.memory_id for h in gone] == ["first"] and flagged == []
    # A chain of HOPS links reaches its end; one more does not.
    chain = {
        f"r{n}": _head(f"r{n}", status="superseded", superseded_by=f"r{n + 1}")
        for n in range(HOPS + 1)
    }
    chain[f"r{HOPS}"] = _head(f"r{HOPS}")
    assert [h.memory_id for h in split_peers(_capture("r0"), chain)[0]] == [f"r{HOPS}"]
    chain[f"r{HOPS}"] = _head(f"r{HOPS}", status="superseded", superseded_by=f"r{HOPS + 1}")
    chain[f"r{HOPS + 1}"] = _head(f"r{HOPS + 1}")
    assert split_peers(_capture("r0"), chain) == ([], [], [])


@pytest.mark.parametrize(
    "held",
    [
        {"pinned": True},
        {"lock_mode": "read_only"},
        {"lock_mode": "no_delete"},
        {"memory_type": "definition"},
    ],
)
def test_a_row_no_retirement_may_take_is_revised_and_flagged_never_superseded(
    held: dict[str, Any],
) -> None:
    """Fails when a keep would supersede its writer's pinned, locked or definition row
    under the base key, directly or through a retired peer, which `apply_refines` would
    then skip without flagging, leaving two rows served."""
    direct = {"held": _head("held", **held)}
    gone, edit_only, flagged = split_peers(_capture("held"), direct)
    assert gone == [] and [h.memory_id for h in edit_only] == ["held"] and flagged == ["held"]
    hop = {"old": _head("old", status="superseded", superseded_by="held"), **direct}
    gone, edit_only, flagged = split_peers(_capture("old"), hop)
    assert gone == [] and [h.memory_id for h in edit_only] == ["held"] and flagged == ["held"]


# --- the move, once per extraction -------------------------------------------------------


def _entry(memory_key: str, value: str) -> _BulkSetEntry:
    return _BulkSetEntry(memory_key=memory_key, value=value, memory_type="semantic")


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, list[str]], list[list[str]]]:
    """`fact_ids_by_keys` answers from the returned map, and records each read's keys."""
    holding: dict[str, list[str]] = {}
    reads: list[list[str]] = []

    async def fact_ids(org: str, namespace: str, keys: list[str], **_: Any) -> dict[str, Any]:
        reads.append(list(keys))
        return {k: holding[k] for k in keys if k in holding}

    monkeypatch.setattr("server.memory.store.fact_ids_by_keys", fact_ids)
    return holding, reads


async def test_rekey_moves_held_keys_in_the_entries_and_the_facts_together(
    held: tuple[dict[str, list[str]], list[list[str]]],
) -> None:
    """Fails when an entry over a held key keeps its key, when its fact keeps the old key
    (its evidence links would miss the sibling row), when a key whose sibling holds a
    fact is moved (bulk_set's guard refuses it there), or when it takes two reads."""
    holding, reads = held
    standup_sibling = sibling_key("standup_time", sha256_value("At ten."))
    holding.update({"deploy_day": ["h1", "h2"], "standup_time": ["s1"], standup_sibling: ["x"]})
    facts = [
        {"key": "deploy_day", "value": NEW},
        {"key": "standup_time", "value": "At ten."},
        {"key": "lunch", "value": "At noon."},
    ]
    state = WorkflowState(org="o", namespace="n", agent="a", session_id="s2", propose=True)
    state.extracted_facts = facts
    entries = [_entry(f["key"], f["value"]) for f in facts]

    moved, replaces = await capture_review.rekey_held(state, entries)

    assert [e.memory_key for e in moved] == [SIBLING, "standup_time", "lunch"]
    assert [f["key"] for f in facts] == [SIBLING, "standup_time", "lunch"]
    assert replaces == {SIBLING: ["h1", "h2"]}
    keys = ["deploy_day", "standup_time", "lunch"]
    siblings = [sibling_key(k, sha256_value(f["value"])) for k, f in zip(keys, facts, strict=True)]
    assert reads == [sorted({*keys, *siblings})]


async def test_the_extraction_writes_the_moved_entries_with_what_they_replace(
    monkeypatch: pytest.MonkeyPatch, held: tuple[dict[str, list[str]], list[list[str]]]
) -> None:
    """Fails when a held capture's bulk write does not carry the moved keys and the map of
    what each replaces, or when a capture that is not held reads the held keys."""
    holding, reads = held
    holding["deploy_day"] = ["h1"]
    sent: list[MemoryBulkSetInput] = []

    async def bulk(batch: MemoryBulkSetInput, **_: Any) -> MemoryBulkSetOutput:
        sent.append(batch)
        return MemoryBulkSetOutput(written=[])

    async def keep_all(_ch: Any, _scope: Any, entries: list[Any]) -> tuple[list[Any], list[Any]]:
        return entries, []

    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", bulk)
    monkeypatch.setattr(pipeline, "drop_deleted_values", keep_all)
    for propose in (True, False):
        state = WorkflowState(org="o", namespace="n", agent="a", session_id="s2", propose=propose)
        await pipeline._write_entries(state, [_entry("deploy_day", NEW)], {})

    held_batch, served_batch = sent
    assert [e.memory_key for e in held_batch.entries] == [SIBLING]
    assert held_batch._replaces == {SIBLING: ["h1"]}
    assert [e.memory_key for e in served_batch.entries] == ["deploy_day"]
    assert served_batch._replaces == {} and len(reads) == 1


# --- the replacement mark ----------------------------------------------------------------


async def test_every_admission_pass_marks_what_a_sibling_replaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass of the bulk write does not read the map from the input (a retry
    pass starts from a new state), when the held rows do not join the proposal's mark
    after its verdict's peers, or when a duplicate gets a mark."""

    async def nothing(*_a: Any, **_k: Any) -> set[str]:
        return set()

    monkeypatch.setattr(capture_review, "rejected_before", nothing)
    monkeypatch.setattr("server.memory.store.keys_holding_facts", nothing)
    batch = MemoryBulkSetInput(
        org="o", namespace="n", agent="a", session_id="s2", entries=[_entry(SIBLING, NEW)]
    )
    batch._propose = True
    batch._replaces = {SIBLING: ["h1"], "dup_key": ["h2"]}
    for _ in range(2):
        state = _BulkWriteState()
        await bulk_set._bulk_review(None, batch, state)
        plan = BulkVerdictPlan()
        plan.memory_rows = [
            {"memory_key": SIBLING, "memory_id": "n1", "status": "proposed"},
            {"memory_key": "dup_key", "memory_id": "n2", "status": "duplicate"},
        ]
        plan.conflict_marks = [("n1", ["v1", "h1"])]
        bulk_set._mark_replacements(state, plan)
        assert plan.conflict_marks == [("n1", ["v1", "h1"])]
        plan.conflict_marks = []
        bulk_set._mark_replacements(state, plan)
        assert plan.conflict_marks == [("n1", ["h1"])]


# --- the keep, on clickhouse-local -------------------------------------------------------

AGENT = principal("writer", subject="sa:agent")  # writes as process:sa:agent
ALICE = principal("admin", subject="alice", service_account=False)  # human:alice

_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_id, memory_key, value, value_json, "
    "status, requires_review, actor, content_sha256, version, source_class, tags, "
    "conflict_with, pinned, superseded_by"
)


def _row(
    n: int,
    key: str,
    text: str,
    *,
    actor: str = WRITER,
    status: str = "active",
    peers: tuple[int, ...] = (),
    pinned: bool = False,
    superseded_by: int = 0,
) -> str:
    """A `loom.memory` row: a capture (waiting, extracted from session `s2`) when
    `status` is `proposed`, else a row an earlier session of its own wrote."""
    session, source = ("s2", "extracted") if status == "proposed" else (f"s1-{n}", "asserted")
    links = [_id(p) for p in peers]
    successor = _id(superseded_by) if superseded_by else ""
    return (
        f"('o', 'n', 'a', '-', '{session}', '{_id(n)}', '{key}', '{text}', '{{}}', "
        f"'{status}', {int(status == 'proposed')}, '{actor}', '{sha256_value(text)}', 1, "
        f"'{source}', ['source_role:assistant'], {links!r}, {int(pinned)}, '{successor}')"
    )


@pytest.fixture
def keep(desk: _Bench, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The keep's reads and flags run on the desk's clickhouse-local; `apply_refines` is
    recorded, each call's arguments in turn."""
    from server.memory.app import conflicts

    calls: list[dict[str, Any]] = []

    async def apply_refines(**kw: Any) -> int:
        calls.append(kw)
        return len(kw["refined_peers"])

    monkeypatch.setattr("server.core.ch.get_client", lambda: desk.ch)
    monkeypatch.setattr(conflicts, "apply_refines", apply_refines)
    return calls


async def _keep(desk: _Bench, auth: Any, texts: dict[str, str]) -> list[Any]:
    hashes = {key: sha256_value(text) for key, text in texts.items()}
    actor = "human:alice" if auth is ALICE else WRITER
    with acting_as(auth):
        return await decide_as_caller(
            "o", "n", list(texts), "accept", actor=actor, approved_sha256=hashes, ch=desk.ch
        )


async def _heads(desk: _Bench) -> dict[str, tuple[str, list[str]]]:
    """Each row's (status, conflict_with) by memory id."""
    rows = await desk.ch.query_all(
        "SELECT toString(memory_id) AS id, status, arrayMap(x -> toString(x), conflict_with) "
        "AS peers FROM loom.memory FINAL"
    )
    return {r["id"]: (r["status"], sorted(r["peers"])) for r in rows}


def _retired(calls: list[dict[str, Any]]) -> list[tuple[str, list[str]]]:
    """(the kept row, the rows it supersedes) for each `apply_refines` call."""
    for kw in calls:
        assert (kw["by_decision"], kw["reason"]) == (True, KEPT_IN_REVIEW), kw
    return [(kw["new_memory_id"], [p.memory_id for p in kw["refined_peers"]]) for kw in calls]


@needs_clickhouse
async def test_a_self_keep_supersedes_its_writers_row_and_flags_the_rest(
    desk: _Bench, keep: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a self-keep supersedes a row under another key or another writer's
    row, does not flag them, or does not supersede its writer's row under the base key."""
    own_namespace(monkeypatch, True)
    await _seed(
        desk,
        _row(1, "deploy_day", OLD),
        _row(2, "deploy_day", "Deploys run on Mondays.", actor=OTHER),
        _row(3, "release_day", "Releases ship on Tuesdays."),
        _row(4, SIBLING, NEW, status="proposed", peers=(1, 2, 3)),
    )
    [out] = await _keep(desk, AGENT, {SIBLING: NEW})

    assert (out.decided, out.status) == (True, "conflicted")
    heads = await _heads(desk)
    assert heads[_id(4)] == ("conflicted", sorted([_id(1), _id(2), _id(3)]))
    assert heads[_id(2)] == heads[_id(3)] == ("conflicted", [_id(4)])
    assert heads[_id(1)] == ("active", [])  # superseded by `apply_refines`, recorded here
    assert _retired(keep) == [(_id(4), [_id(1)])]


@needs_clickhouse
@pytest.mark.parametrize("own", [True, False])
async def test_own_admin_keep_replaces(
    desk: _Bench, keep: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    """Fails when an administrator's attesting keep of the agent's capture, in a namespace
    that is the administrator's own, does not replace what the agent's own keep would,
    or when the same keep elsewhere does anything but flag every peer."""
    own_namespace(monkeypatch, own)
    await _seed(
        desk, _row(1, "deploy_day", OLD), _row(4, SIBLING, NEW, status="proposed", peers=(1,))
    )
    [out] = await _keep(desk, ALICE, {SIBLING: NEW})

    heads = await _heads(desk)
    if own:
        assert (out.status, heads[_id(1)]) == ("active", ("active", []))
        assert _retired(keep) == [(_id(4), [_id(1)])]
    else:
        assert (out.status, heads[_id(1)]) == ("conflicted", ("conflicted", [_id(4)]))
        assert keep == []


@needs_clickhouse
async def test_a_later_sibling_keep_replaces_the_first_and_never_flags_the_retired_row(
    desk: _Bench, keep: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the keep of a second sibling of a row that an earlier keep retired finds
    nothing to replace, or flags the retired row back to `conflicted`."""
    own_namespace(monkeypatch, True)
    first = sibling_key("deploy_day", sha256_value("Deploys run on Thursdays."))
    await _seed(
        desk,
        _row(1, "deploy_day", OLD, status="superseded", superseded_by=2),
        _row(2, first, "Deploys run on Thursdays."),
        _row(4, SIBLING, NEW, status="proposed", peers=(1,)),
    )
    [out] = await _keep(desk, AGENT, {SIBLING: NEW})

    assert out.status == "active"
    assert (await _heads(desk))[_id(1)] == ("superseded", [])
    assert _retired(keep) == [(_id(4), [_id(2)])]


@needs_clickhouse
async def test_an_accept_elsewhere_never_flags_a_retired_peer(
    desk: _Bench, keep: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an attesting accept outside an own namespace writes `conflicted` over a
    peer that retired while the proposal waited, serving it again."""
    own_namespace(monkeypatch, False)
    await _seed(
        desk,
        _row(1, "deploy_day", OLD, status="superseded", superseded_by=2),
        _row(2, "deploy_day_v2", "Deploys run on Thursdays."),
        _row(4, SIBLING, NEW, status="proposed", peers=(1,)),
    )
    await _keep(desk, ALICE, {SIBLING: NEW})
    assert (await _heads(desk))[_id(1)] == ("superseded", [])


@needs_clickhouse
async def test_a_keep_over_the_writers_pinned_row_flags_it_beside_the_kept_one(
    desk: _Bench, keep: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a keep over its writer's pinned row leaves two unflagged rows served, or
    asks `apply_refines` to retire it, which skips a pinned row without flagging it."""
    own_namespace(monkeypatch, True)
    await _seed(
        desk,
        _row(1, "deploy_day", OLD, pinned=True),
        _row(4, SIBLING, NEW, status="proposed", peers=(1,)),
    )
    [out] = await _keep(desk, AGENT, {SIBLING: NEW})

    assert out.status == "conflicted"
    assert (await _heads(desk))[_id(1)] == ("conflicted", [_id(4)])
    assert keep == []


@needs_clickhouse
async def test_two_siblings_kept_in_one_call_leave_one_served(
    desk: _Bench, keep: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when two siblings of one row kept together both stay served: the later in
    key order must replace the earlier, which replaced the old row."""
    own_namespace(monkeypatch, True)
    first_text = "Deploys run on Thursdays."
    first = sibling_key("deploy_day", sha256_value(first_text))
    later, earlier = sorted([(first, 3, first_text), (SIBLING, 4, NEW)], reverse=True)
    await _seed(
        desk,
        _row(1, "deploy_day", OLD),
        _row(3, first, first_text, status="proposed", peers=(1,)),
        _row(4, SIBLING, NEW, status="proposed", peers=(1,)),
    )
    outs = await _keep(desk, AGENT, {SIBLING: NEW, first: first_text})

    assert [o.status for o in outs] == ["active", "active"]
    assert _retired(keep) == [(_id(earlier[1]), [_id(1)]), (_id(later[1]), [_id(earlier[1])])]


@needs_clickhouse
async def test_a_keep_stands_when_its_replaced_rows_are_not_retired(
    desk: _Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed retirement undoes or fails the keep, or passes unrecorded."""
    from server.memory.app import conflicts

    async def broken(**_: Any) -> int:
        raise RuntimeError("supersede failed")

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr("server.core.ch.get_client", lambda: desk.ch)
    monkeypatch.setattr(conflicts, "apply_refines", broken)
    monkeypatch.setattr(degradations, "partial", lambda p, effect, *_: noted.append((p, effect)))
    own_namespace(monkeypatch, True)
    await _seed(
        desk, _row(1, "deploy_day", OLD), _row(4, SIBLING, NEW, status="proposed", peers=(1,))
    )
    [out] = await _keep(desk, AGENT, {SIBLING: NEW})

    assert (out.decided, out.status) == (True, "active")
    assert ("memory", "replaced_not_retired") in noted


async def _seed(desk: _Bench, *rows: str) -> None:
    await desk.ch.execute(f"INSERT INTO loom.memory ({_COLUMNS}) VALUES " + ", ".join(rows))


# --- the listing -------------------------------------------------------------------------


def _listed(key: str, conflict_with: list[str], *, capture: bool = True) -> dict[str, Any]:
    """A located proposal: a capture of the writer's session `s2`, or a namespace-wide
    proposal."""
    return {
        "memory_key": key,
        "actor": WRITER,
        "conflict_with": conflict_with,
        "source_class": "extracted" if capture else "asserted",
        "session_id": "s2" if capture else "-",
        "tags": ["source_role:assistant", "decision:proposed"],
    }


def _page(rows: list[dict[str, Any]]) -> list[MemoryProposal]:
    return [
        MemoryProposal(
            memory_key=r["memory_key"],
            memory_id=f"p{n}",
            tags=r["tags"],
            conflict_with=r["conflict_with"],
        )
        for n, r in enumerate(rows)
    ]


def _stored(mid: str, *, user_id: str = "-", **more: Any) -> SimpleNamespace:
    """A replaced row as `peer_heads` reads it."""
    fields = {
        "sensitivity": "",
        "value": f"text of {mid}",
        "content_sha256": sha256_value(f"text of {mid}"),
        "tags": ["topic:deploys", "decision:proposed"],
        "session_id": "s1",
        **more,
    }
    return _head(mid, user_id=user_id, **fields)


@pytest.fixture
def peers(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`peer_heads` answers these rows, and counts under `reads` the calls that name a
    row, the only ones that read."""
    stored: dict[str, Any] = {"reads": 0}

    async def peer_heads(org: str, namespace: str, rows: list[Any], **_: Any) -> dict[str, Any]:
        if not rows:
            return {}
        stored["reads"] += 1
        return {k: v for k, v in stored.items() if k != "reads"}

    monkeypatch.setattr(capture_review, "peer_heads", peer_heads)
    return stored


async def test_a_listed_capture_names_every_row_its_keep_replaces(peers: dict[str, Any]) -> None:
    """Fails when the listing hides a row a keep would replace, names a `high` row's text
    or hash, gives a replaced row tags without the capture's roles, misses a `by_edit`
    row, or counts what a keep flags wrongly."""
    replaced = [f"old{n}" for n in range(5)]
    peers.update({mid: _stored(mid) for mid in replaced})
    peers["pinned"] = _stored("pinned", pinned=True)
    peers["secret"] = _stored("secret", sensitivity="high")
    peers["theirs"] = _stored("theirs", actor=OTHER)
    rows = [
        _listed(SIBLING, [*replaced, "pinned", "secret", "theirs"]),
        _listed("plain", ["theirs", "pinned"], capture=False),
    ]
    page = _page(rows)
    await proposals_ops._name_replaced("o", "n", page, rows, WHOLE_NAMESPACE, own=True)

    capture, plain = page
    assert [r.memory_id for r in capture.replaces] == ["old0", "old1", "old2", "old3", "old4"]
    assert (capture.replaces_total, capture.flagged_total) == (7, 2)
    first = capture.replaces[0]
    assert (first.value_preview, first.content_sha256, first.by_edit) == (
        "text of old0",
        sha256_value("text of old0"),
        False,
    )
    assert first.kept_tags == memory_stage.adopted_tags(
        ["topic:deploys", "decision:proposed", "source_role:assistant"], roles=("user",)
    )
    assert "decision:proposed" not in first.kept_tags
    assert (plain.replaces, plain.flagged_total) == ([], 2)


async def test_by_edit_and_high_rows_are_named_after_the_superseded_ones(
    peers: dict[str, Any],
) -> None:
    """Fails when a `by_edit` row is not marked, or a `high` row serves its text, hash or
    tags."""
    peers["pinned"] = _stored("pinned", pinned=True)
    peers["secret"] = _stored("secret", sensitivity="high")
    rows = [_listed(SIBLING, ["pinned", "secret"])]
    page = _page(rows)
    await proposals_ops._name_replaced("o", "n", page, rows, WHOLE_NAMESPACE, own=True)

    secret, pinned = page[0].replaces
    assert (secret.memory_id, secret.value_preview, secret.content_sha256) == ("secret", "", "")
    assert (secret.by_edit, secret.kept_tags) == (False, [])
    assert (pinned.memory_id, pinned.by_edit, pinned.value_preview) == (
        "pinned",
        True,
        "text of pinned",
    )
    assert page[0].flagged_total == 1


async def test_a_page_elsewhere_flags_every_peer_and_reads_none(peers: dict[str, Any]) -> None:
    """Fails when a page in a namespace that is not the caller's own names a replaced
    row, reads the peers, or counts other than the `conflict_with` an accept flags."""
    peers["old"] = _stored("old")
    rows = [_listed(SIBLING, ["old", "gone"])]
    page = _page(rows)
    await proposals_ops._name_replaced("o", "n", page, rows, WHOLE_NAMESPACE, own=False)

    assert (page[0].replaces, page[0].replaces_total, page[0].flagged_total) == ([], 0, 2)
    assert peers["reads"] == 0


async def test_a_replaced_row_outside_the_callers_scope_is_not_named(
    peers: dict[str, Any],
) -> None:
    """Fails when a caller whose read scope is narrowed to one user sees the text of
    another user's row through `replaces`."""
    peers["mine"] = _stored("mine", user_id="u1")
    peers["hidden"] = _stored("hidden", user_id="u2")
    rows = [_listed(SIBLING, ["mine", "hidden"])]
    page = _page(rows)
    scope = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    await proposals_ops._name_replaced("o", "n", page, rows, scope, own=True)

    assert [r.memory_id for r in page[0].replaces] == ["mine"]
    assert "text of hidden" not in json.dumps([r.model_dump() for r in page[0].replaces])
