# ruff: noqa: F811 — the `writer`, `wired` and `pipeline` fixtures are imported and named in signatures
"""A write with no caller that rewrites rows it reads judges its peers as no principal.

The decision extractor (the `decision_mining` and `code_pr_decisions` workers, `loom
decisions extract` and `extract-pr`), the decision cascade, the re-derivation worker, a
narrowing's split in the retirement worker, the code link worker's revisions and the close
of a correction the curator prepared run in no request: no token is bound, so a read that
takes the request's label scope reads the plain filter, every row of the namespace, a row
that carries a removal entry whose rule lapsed among them. Such a row is served only to a
reader the gate admits to the removed namespace, while what a write's verdict leaves (the
row stored or refused, its status, a peer's flag) is served to every reader.

Each of them rewrites a row it read, held to its hash, so the scope of no principal cannot
bind all its reads (`label_scope.judged_as`): its own row would read as missing when it
carries such an entry. It binds that scope for its peers alone
(`label_scope.peers_judged_as`): the conflict check's peer reads, the other rows of its
key, a pinned row of its key under another agent, user or session, a restored row's
duplicate original and conflict peers and the frozen decisions the extractor weighs a
candidate against answer through it, and its own row is read as it is read outside.
"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope, org_registry
from server.core.hashing import served_content_sha256
from server.core.label_scope import Removal
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemoryUpdateByIdOutput
from server.memory.app import conflicts as cf
from server.memory.app import key_supersession
from server.memory.app import update as update_mod
from server.memory.app import write as write_mod
from server.memory.domain.conflicts import ConflictResult
from server.memory.store import MemoryRow, pg_memory
from server.memory.store import reads as memory_reads
from server.memory.store.rows import Identity, key_in_namespace
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit import test_memory_update_conflict as update_conflict
from tests.unit import test_write_verdict_readable_peers as peers
from tests.unit.test_memory_code_rename_plan import _revise as _rename
from tests.unit.test_memory_code_rename_plan import listing, writer  # noqa: F401 — fixture reuse
from tests.unit.test_memory_set_verdict import _input
from tests.unit.test_memory_update_conflict import pipeline, wired  # noqa: F401 — fixture reuse
from tests.unit.test_queued_write_label_scope import labels  # noqa: F401 — autouse fixture
from tests.unit.test_write_verdict_readable_peers import _CASES, LAPSED, NS, _set

ORG = "test"  # the org the memory.set and update harnesses write to
# A row of the namespace carrying the lapsed entry, and one carrying none.
HIDDEN = {"namespace": NS, "reach_removed": [LAPSED]}
PLAIN = {"namespace": NS, "reach_removed": []}

# The real functions, before a test wraps them.
_HEAD = peers._head
_REVISE = update_mod.revise_as_pipeline
_CHECK = cf.check_on_commit


def _unattended() -> Any:
    """The binding each writer takes: its peers judged as no principal."""
    return label_scope.peers_judged_as(namespace_labels.unattended_loader())


# --- the binding ------------------------------------------------------------------------


async def test_a_bound_writes_peers_are_read_as_no_principal_and_its_own_rows_as_outside() -> None:
    """Fails when a write with no caller reads its peers with the plain filter, which
    serves it a row whose removal lapsed, or when the binding hides that row from the
    reads of its own rows too."""
    params = {"org": ORG, "ns": NS}
    assert label_scope.admits(HIDDEN, await cf._peer_label(params, 0))
    with _unattended():
        assert not label_scope.admits(HIDDEN, await cf._peer_label(params, 0))
        assert not label_scope.admits(HIDDEN, await key_supersession.same_key_scope(ORG, NS))
        assert label_scope.admits(PLAIN, await cf._peer_label(params, 0))
        # Every read outside a peer read, of the write's own row among them.
        assert label_scope.admits(HIDDEN, await label_scope.scope(ORG, [NS]))
        assert not label_scope.scoped()
    assert label_scope.admits(HIDDEN, await cf._peer_label(params, 0))


async def test_with_auth_off_the_binding_binds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a server without sign-in, where every caller reads every row, hides a
    row from a write's peers."""
    monkeypatch.setattr(settings, "auth_required", False)
    with _unattended():
        assert await cf._peer_label({"org": ORG, "ns": NS}, 0) == label_scope.LabelScope(
            targets=(NS,)
        )


# --- a decision beside a hidden decision, in each writer ----------------------------------


def _decision_head(value: str, pinned: int, removed: str) -> dict[str, Any]:
    """The peer's Postgres head as a decision's."""
    return {**_HEAD(value, pinned, removed), "memory_type": "decision"}


async def _decided(
    monkeypatch: pytest.MonkeyPatch, verdict: str, removed: str | None
) -> dict[str, Any]:
    """What a decision's row written with `verdict`'s case's value leaves
    (`decision.set_decision_row` writes it through memory.set), beside a decision peer
    carrying `removed` (None: no such row): `test_write_verdict_readable_peers._set`, the
    real conflict check."""
    run_id = _CASES[verdict][1]

    async def decide(value: str) -> Any:
        row = _input(value=value, run_id=run_id, memory_type="decision")
        return await write_mod.handle_memory_set(row)

    monkeypatch.setattr(peers, "_head", _decision_head)
    return await _set(monkeypatch, verdict, removed, write=decide)


async def _in_extractor(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    """`decision_extract.extract_source`, the run of `loom decisions extract`, `extract-pr`
    and both mining workers, making `write` at its first step and stopping there."""
    from server.memory.app import decision_extract

    async def read_own(*_: Any, **__: Any) -> tuple[list[Any], str]:
        await write()
        return [], "stopped"

    monkeypatch.setattr(decision_extract, "_read_own", read_own)
    source = SimpleNamespace(source_uri="runbook.md", windows=[])
    await decision_extract.extract_source(
        ORG,
        SimpleNamespace(),  # type: ignore[arg-type]
        source,  # type: ignore[arg-type]
        dry_run=False,
        max_per_section=1,
        read_deadline=None,
        may_write=None,
        writes=None,
    )


async def _in_extractor_task(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    """The extractor making `write` as it makes each of its writes, a task of the run's
    task set (`decision_extract._whole`, `TaskSet.spawn`), in a run cancelled while the
    write waits: the write goes on after the run has left, until `finish_writes` drains
    it, as the mining worker drains a cancelled run's writes."""
    from server.core.background import TaskSet
    from server.memory.app import decision_extract

    units = TaskSet()
    started, go = asyncio.Event(), asyncio.Event()

    async def held() -> None:
        started.set()
        await go.wait()
        await write()

    async def read_own(*_: Any, **__: Any) -> tuple[list[Any], str]:
        await decision_extract._whole(units, held())
        return [], "stopped"

    monkeypatch.setattr(decision_extract, "_read_own", read_own)
    source = SimpleNamespace(source_uri="runbook.md", windows=[])
    run = asyncio.ensure_future(
        decision_extract.extract_source(
            ORG,
            SimpleNamespace(),  # type: ignore[arg-type]
            source,  # type: ignore[arg-type]
            dry_run=False,
            max_per_section=1,
            read_deadline=None,
            may_write=None,
            writes=units,
        )
    )
    await started.wait()
    run.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await run
    go.set()
    await decision_extract.finish_writes(units)


async def _in_cascade(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    """A pass of the decision cascade making `write` past its cell check, then ending as at
    a shut cell gate."""
    from server.memory.app import decision_cascade

    async def refused() -> None:
        await write()

    monkeypatch.setattr(org_registry, "work_refused", refused)
    await decision_cascade.run(decision_cascade.WORKER)


async def _in_rederive(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    """A pass of the re-derivation worker making `write` at its read of the late rows,
    which finds none, nor any due."""
    from server.memory.app import decision_rederive

    async def refused() -> list[str]:
        return []

    async def late(*_: Any, **__: Any) -> list[Any]:
        await write()
        return []

    async def due(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(decision_rederive.store, "late", late)
    monkeypatch.setattr(decision_rederive.store, "due", due)
    await decision_rederive.run_pass(deadline_s=30.0)


async def _in_retirement_split(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    """The split a narrowing's retirement entry runs (`source_retirements._decisions_split`),
    making `write` and answering that another run holds it."""
    from server.knowledge.app import source_narrowing, source_retirements

    async def split(*_: Any, **__: Any) -> Any:
        await write()
        return SimpleNamespace(running=True)

    monkeypatch.setattr(source_narrowing, "split_decisions", split)
    item = SimpleNamespace(queued_at="q-1")
    run = SimpleNamespace(budget=SimpleNamespace(exhausted=lambda: False))
    found = SimpleNamespace(add_split=lambda out: None)
    await source_retirements._decisions_split(SimpleNamespace(), item, run, found)  # type: ignore[arg-type]


async def _in_owed_split(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    """The split the copy age scan runs again while a narrowing owes it
    (`source_retirements._split_owed`), making `write` and leaving the split owed."""
    from server.knowledge.app import source_narrowing, source_retirements
    from server.knowledge.domain.sources import MIRRORED_ACCESS

    src = SimpleNamespace(org=ORG, namespace=NS, source_id="src-1", access=MIRRORED_ACCESS)

    async def get_source(*_: Any) -> Any:
        return src

    async def pending(_: Any) -> bool:
        return False

    async def split(*_: Any, **__: Any) -> Any:
        await write()
        return SimpleNamespace(final=False, settled=False)

    monkeypatch.setattr(source_retirements.store, "get_source", get_source)
    monkeypatch.setattr(source_retirements.source_ops, "_retirement_pending", pending)
    monkeypatch.setattr(source_narrowing, "split_decisions", split)
    row = SimpleNamespace(org=ORG, namespace=NS, name="wiki", source_id="src-1")
    row.access = MIRRORED_ACCESS
    budget = SimpleNamespace(exhausted=lambda: False)
    found = SimpleNamespace(add_split=lambda out: None, narrowed_for_a_person=0)
    owed = {source_narrowing.SPLIT_OWED: "q-1"}
    await source_retirements._split_owed(row, owed, budget, found)  # type: ignore[arg-type]


_WRITERS = {
    "extractor": _in_extractor,
    "extractor_task": _in_extractor_task,
    "cascade": _in_cascade,
    "rederive": _in_rederive,
    "retirement_split": _in_retirement_split,
    "owed_split": _in_owed_split,
}


async def _written_in(
    monkeypatch: pytest.MonkeyPatch, writer_name: str, verdict: str, removed: str | None
) -> dict[str, Any]:
    """What `_decided` leaves when the writer `writer_name` makes the write."""
    left: list[dict[str, Any]] = []

    async def write() -> None:
        left.append(await _decided(monkeypatch, verdict, removed))

    await _WRITERS[writer_name](monkeypatch, write)
    (out,) = left
    return out


@pytest.mark.parametrize("verdict", ["conflict", "merge"])
@pytest.mark.parametrize("writer_name", list(_WRITERS))
async def test_a_decision_beside_a_decision_some_reader_is_not_served_lands_as_without_it(
    monkeypatch: pytest.MonkeyPatch, writer_name: str, verdict: str
) -> None:
    """Two worlds for each decision writer, the namespace holding a decision that carries
    an entry lapsed for some of its readers, and holding none: the decision the writer
    writes leaves the same answer, stored row, receipt and flags in both. Fails when the
    writer judges it with the plain filter: the decision is stored `conflicted` beside the
    hidden one, which is flagged with it."""
    hidden = await _written_in(monkeypatch, writer_name, verdict, LAPSED)
    missing = await _written_in(monkeypatch, writer_name, verdict, None)
    assert hidden == missing
    assert missing["answer"][:2] == ("clear", "active") and missing["flagged"] == []


async def test_a_decision_beside_one_every_reader_reads_is_still_judged_beside_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the binding keeps a write off a peer every reader of the namespace reads:
    a decision carrying no entry, or one whose rule holds."""
    for removed in ("", peers.STANDING):
        met = await _written_in(monkeypatch, "extractor", "conflict", removed)
        assert met["answer"][:2] == ("conflict", "conflicted") and met["flagged"]


# --- the extractor's frozen restatement --------------------------------------------------

_FROZEN = "design/spilling/final"  # another writer's key, close to the candidate


async def _restated(
    monkeypatch: pytest.MonkeyPatch, removed: str | None, *, behind: bool = False
) -> tuple[int, list[str], list[str]]:
    """What the extractor leaves for a candidate close to a decision a person pinned
    under another key, that decision carrying `removed` (None: no such decision): how many
    decisions it records, and the action and note each candidate ends with
    (`decision_extract._frozen_restatement`, over `test_decision_extract`'s run of a
    document in `ns`). `behind`: a pinned decision every reader reads sits under a third
    key, less close, and the check reads one key. The search of the decisions reads every
    row, as a read with no caller does."""
    from tests.unit import test_decision_extract as extract

    async def removals(org: str) -> namespace_labels._Removals:
        entries = tuple(Removal("ns", removed, 0, "default_label") for removed in ("s", "q"))
        return namespace_labels._Removals(entries)

    monkeypatch.setattr(namespace_labels, "_removals", removals)
    world = extract._World(monkeypatch, [extract._candidate()])
    if removed is not None:
        world.add(_FROZEN, agent="alice-agent", pinned=True, reach_removed=[removed])
        world.search_hits.append(SimpleNamespace(memory_key=_FROZEN, similarity=0.95))
    if behind:
        monkeypatch.setattr(settings, "memory_decision_extract_restatement_top_k", 1)
        world.add("design/spilling/kept", agent="bob-agent", pinned=True)
        world.search_hits.append(SimpleNamespace(memory_key="design/spilling/kept", similarity=0.9))
    report = await extract._run()
    records = report.records
    return len(world.recorded), [r.action for r in records], [r.note for r in records]


async def test_a_candidate_beside_a_frozen_decision_some_reader_is_not_served_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds for the extractor: the namespace holding a pinned decision under another
    key, close to the candidate and carrying an entry lapsed for some of its readers, and
    holding none. The candidate is written in both. Fails when the run judges that
    decision with the plain filter: the candidate reads as already recorded by it and is
    not written, so a reader not served the pinned decision is served neither."""
    hidden = await _restated(monkeypatch, LAPSED)
    missing = await _restated(monkeypatch, None)
    assert hidden == missing
    assert missing[:2] == (1, ["written"])


async def test_a_frozen_key_some_reader_is_not_served_takes_no_place_among_the_keys_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds for the extractor reading one key for a frozen restatement: the closest
    key holds a pinned decision that carries a lapsed entry, or no such key, and a less
    close key holds one every reader reads. The candidate is already recorded by that one
    in both. Fails when the hidden key takes the one place: the check finds no frozen row
    there, reads no other key, and the candidate is written."""
    hidden = await _restated(monkeypatch, LAPSED, behind=True)
    missing = await _restated(monkeypatch, None, behind=True)
    assert hidden == missing
    note = "already recorded by bob-agent under design/spilling/kept"
    assert missing == (0, ["already_recorded"], [note])


async def test_a_candidate_beside_a_frozen_decision_every_reader_reads_is_not_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the binding keeps the run off a frozen decision every reader of the
    namespace reads: one carrying no entry, or one whose rule holds."""
    for removed in ("", peers.STANDING):
        assert (await _restated(monkeypatch, removed))[:2] == (0, ["already_recorded"])


# --- the code link worker's revision ------------------------------------------------------


def _label_honest(row: MemoryRow) -> Any:
    """`memory.get_by_id` over `row` alone, which the store answers only when the current
    label scope of the row's target admits it, as `reads._row_by_id` renders it."""

    async def get_by_id(memory_id: str, **kw: Any) -> MemoryRow | None:
        if memory_id != row.memory_id:
            return None
        held = await label_scope.scope(kw["org"], [kw["namespace"]])
        return row if label_scope.admits(row, held) else None

    return get_by_id


async def _revised(
    monkeypatch: pytest.MonkeyPatch,
    wired: Any,
    verdict: str,
    removed: str | None,
    *,
    own: str = "",
) -> dict[str, Any]:
    """What a pipeline's revision (`update.revise_as_pipeline`, the code link worker's
    write) of a row, carrying `own`, to `verdict`'s case's value leaves beside a peer under
    another key carrying `removed` (None: no such row): whether it was written, refused or
    skipped, the rows it stores and the peers it flags. The check is the real one, over
    the peers the Postgres arm of the peer read finds, and the row is read as the store
    reads it (`_label_honest`)."""
    value, _, peer_value, dist, pinned = _CASES[verdict]
    row = update_conflict._row(
        actor="human:alice",
        source_class="asserted",
        status="active",
        conflict_with=[],
        reach_removed=[own] if own else [],
    )
    ch, calls = wired(ConflictResult(verdict="clear", peers=[]), row=row)
    peer = {**_HEAD(peer_value, pinned, removed or ""), "memory_key": "release_day"}
    peer["memory_id"] = update_conflict._ID_P
    heads = {} if removed is None else {"release_day": peer}
    plain_query = ch.query_all

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "FROM loom.memory_embeddings FINAL" in sql and "k" in (params or {}):
            # Stage A proposes the peer's key whatever this world holds there.
            return [
                {"namespace": NS, "agent": "cursor", "user_id": "-", "session_id": "-"}
                | {"memory_key": "release_day", "dist": dist}
            ]
        return await plain_query(sql, params, **kw)

    async def heads_by_keys(keys: list[tuple[str, ...]], **_: Any) -> dict[Any, Any]:
        return {k: heads[k[5]] for k in keys if k[5] in heads}

    async def exact(*_: Any) -> str:
        return "exact"

    async def check(**kw: Any) -> ConflictResult:
        rows = await cf.peer_rows(
            org=kw["org"],
            namespace=kw["namespace"],
            memory_type=kw["memory_type"],
            memory_key=kw["memory_key"],
            embedding=kw["new_embedding"],
            max_distance=0.3,
            user_id=kw["new_user_id"],
            write_scope=kw["write_scope"],
            from_heads=True,
            label_set_id=kw.get("label_set_id", 0),
        )
        return await _CHECK(
            **{
                **kw,
                "candidate_rows": rows,
                "resolved_threshold": 0.85,
                "resolved_duplicate_threshold": 0.97,
                "resolved_policy": "auto_reinforce",
                "allowlisted_keys": {},
            }
        )

    monkeypatch.setattr(ch, "query_all", query_all)
    monkeypatch.setattr(cf, "get_client", lambda: ch)
    monkeypatch.setattr(pg_memory, "heads_by_keys", heads_by_keys)
    monkeypatch.setattr(cf, "_serving_method", exact)
    monkeypatch.setattr(cf, "check_on_commit", check)
    monkeypatch.setattr("server.memory.store.get_by_id", _label_honest(row))
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", False)
    try:
        out = await _REVISE(
            ORG,
            NS,
            row.memory_id,
            value,
            at_key=key_in_namespace(row),
            if_match_sha256=served_content_sha256(row.value),
            if_match_files=row.files,
        )
        answer: tuple[Any, ...] = ("written" if out.updated else "skipped", out.conflict_verdict)
    except Exception as e:  # noqa: BLE001 — a refusal is what the revision leaves
        answer = ("refused", getattr(e, "status_code", type(e).__name__))
    stored = [(t, [peers._kept(r) for r in rows]) for t, rows in ch.inserts]
    return {"answer": answer, "stored": stored, "flagged": calls.marked}


async def _revised_by_the_link_worker(
    monkeypatch: pytest.MonkeyPatch,
    world: dict[str, Any],
    wired: Any,
    verdict: str,
    removed: str | None,
    *,
    own: str = "",
) -> dict[str, Any]:
    """What `_revised` leaves when the code link worker makes the revision
    (`code_renames.revise`, over the rename plan tests' `world`)."""
    left: list[dict[str, Any]] = []

    async def revise_as_pipeline(*_: Any, **__: Any) -> MemoryUpdateByIdOutput:
        left.append(await _revised(monkeypatch, wired, verdict, removed, own=own))
        return MemoryUpdateByIdOutput(updated=True, content_sha256="revised")

    monkeypatch.setattr(update_mod, "revise_as_pipeline", revise_as_pipeline)
    assert await _rename(world)
    (out,) = left
    return out


@pytest.mark.parametrize("verdict", ["merge", "conflict", "rejected"])
async def test_a_code_link_revision_beside_a_row_some_reader_is_not_served_lands_as_without_it(
    monkeypatch: pytest.MonkeyPatch,
    writer: dict[str, Any],
    wired: Any,
    pipeline: Any,
    verdict: str,
) -> None:
    """Two worlds for the code link worker's revision of a memory's text, beside a peer
    carrying an entry lapsed for some of the namespace's readers, and beside none: the
    revision is written the same in both. Fails when the worker judges it with the plain
    filter: the revision, which may mark no peer, is refused 409 beside the hidden row,
    and the memory keeps the text it had."""
    hidden = await _revised_by_the_link_worker(monkeypatch, writer, wired, verdict, LAPSED)
    missing = await _revised_by_the_link_worker(monkeypatch, writer, wired, verdict, None)
    assert hidden == missing
    assert missing["answer"] == ("written", "clear")


# --- the curator's prepared correction --------------------------------------------------

_FACT_ID = "00000000-0000-0000-0000-0000000000f1"


def _reported(removed: str, memory_type: str = "semantic") -> MemoryRow:
    """The reported fact, at the key the `memory.set` harness writes, carrying `removed`:
    a `memory_type` row there."""
    return MemoryRow(
        memory_id=_FACT_ID,
        org=ORG,
        namespace=NS,
        agent="cursor",
        user_id="-",
        session_id="-",
        memory_key="release_day",
        memory_type=memory_type,
        value="Deploys happen on Thursday",
        confidence=0.9,
        version=1,
        pinned=False,
        created_at=update_conflict._NOW,
        expires_at=None,
        reach_removed=[removed] if removed else [],
    )


def _correcting(
    monkeypatch: pytest.MonkeyPatch, fact: MemoryRow, ended: list[str], bound: Any = None
) -> Any:
    """A write for the `memory.set` harness: the curator's correction step prepares a plan
    revising `fact` to the value (`curator_corrections._planned`), inside `bound` when one
    is given, and `ended` keeps the code the fact ends with. The close runs the checks of
    the plan that read memory rows as `correction_plan.checked` runs them: the read of the
    fact by id, which the store answers as the current label scope admits it, and the dry
    run of the write, which reads the fact's key (`memory_repo.live_heads_of_key`, every
    head whatever the scope admits) and its peers. The checks of the plan's citations and
    reports are left out. Answers the dry run's answer."""
    import server.memory.store as memory_repo
    from server.knowledge.app import correction_plan, corrections
    from server.memory.app import curator_corrections as cc
    from tests.unit.test_worker_write_label_scope import _answered, _answering

    async def close(
        org: str, namespace: str, correction_id: str, result: str, reason: str, _: Any, plan: Any
    ) -> None:
        await correction_plan.checked(
            {"org": org, "namespace": namespace}, plan, admin=False, person=None
        )

    async def cancel(org: str, namespace: str, correction_id: str, code: str, _: Any) -> None:
        return None

    async def none(*_: Any, **__: Any) -> set[str]:
        return set()

    async def uncited(row: Any, plan: Any) -> tuple[list[list[Any]], list[Any]]:
        return [[] for _ in plan.items], []

    async def heads(identity: Any, memory_key: str, **_: Any) -> list[MemoryRow]:
        return [fact] if memory_key == fact.memory_key else []

    async def correct(value: str) -> Any:
        seen: list[Any] = []
        other = memory_repo.get_by_id
        honest = _label_honest(fact)

        async def by_id(memory_id: str, **kw: Any) -> MemoryRow | None:
            read = honest if memory_id == fact.memory_id else other
            return await read(memory_id, **kw)

        monkeypatch.setattr(write_mod, "handle_memory_set", _answering(seen))
        monkeypatch.setattr(memory_repo, "get_by_id", by_id)
        monkeypatch.setattr(memory_repo, "live_heads_of_key", heads)
        monkeypatch.setattr(corrections, "close_correction", close)
        monkeypatch.setattr(corrections, "cancel_correction", cancel)
        monkeypatch.setattr(correction_plan, "_refuse_unshared", none)
        monkeypatch.setattr(correction_plan, "_references", uncited)
        monkeypatch.setattr(correction_plan, "_supported", none)
        monkeypatch.setattr(correction_plan, "_resolved", none)
        at = cc._Pass(ORG, NS, 0.0, "run-1", "full", True)
        report = SimpleNamespace(report_id="report-1", version=1)
        sha = served_content_sha256(fact.value)
        reported = cc._Fact(report, fact.memory_id, fact.version, sha, fact.value)  # type: ignore[arg-type]
        with bound or nullcontext():
            ended.append(await cc._planned(at, reported, "correction-1", value, []))
        return _answered(seen) if seen else None

    return correct


async def _corrected(
    monkeypatch: pytest.MonkeyPatch, verdict: str, removed: str | None
) -> dict[str, Any]:
    """What the curator's correction step leaves when its plan revises the reported fact
    to `verdict`'s case's value beside a peer under another key carrying `removed` (None:
    no such row): the dry run's answer and the code the fact ends with, `prepared` or the
    refusal that cancels the correction."""
    ended: list[str] = []
    left = await _set(
        monkeypatch, verdict, removed, write=_correcting(monkeypatch, _reported(""), ended)
    )
    return {**left, "code": ended}


@pytest.mark.parametrize("verdict", ["merge", "conflict", "rejected"])
async def test_a_prepared_correction_beside_a_row_some_reader_is_not_served_ends_as_without_it(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """Two worlds for the curator's correction step: the namespace holding a peer that
    carries an entry lapsed for some of its readers, and holding none. The close's dry run
    of the plan's write leaves the same answer in both, and the reported fact ends
    `prepared`. Fails when the close judges the peers with the plain filter: a merge
    cancels the correction as `already_stated` and a pinned peer as `pinned_conflict`."""
    hidden = await _corrected(monkeypatch, verdict, LAPSED)
    missing = await _corrected(monkeypatch, verdict, None)
    assert hidden == missing
    assert missing["answer"][0] == "clear" and missing["code"] == ["prepared"]


async def test_a_prepared_correction_of_a_fact_that_carries_a_lapsed_entry_ends_prepared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported fact itself carries a lapsed entry: the close reads it as a read with
    no caller does, and the fact ends `prepared`, beside no peer. Fails when the close is
    judged in the scope of no principal for every read (`label_scope.judged_as`), which
    answers the fact as missing and cancels the correction `target_not_found`."""
    fact = _reported(LAPSED)
    ended: list[str] = []
    left = await _set(monkeypatch, "conflict", None, write=_correcting(monkeypatch, fact, ended))
    assert left["answer"][0] == "clear" and ended == ["prepared"]
    whole = label_scope.judged_as(namespace_labels.unattended_loader())
    ended.clear()
    await _set(monkeypatch, "conflict", None, write=_correcting(monkeypatch, fact, ended, whole))
    assert ended == ["target_not_found"]


# --- the writer's own row -----------------------------------------------------------------


async def test_a_revised_row_that_carries_a_lapsed_entry_is_still_rewritten(
    monkeypatch: pytest.MonkeyPatch, writer: dict[str, Any], wired: Any, pipeline: Any
) -> None:
    """The code link worker's revision of a memory whose own row carries a lapsed entry is
    written over it, with the row's label columns, beside no peer. Fails when the worker
    reads the row in the scope of no principal (`label_scope.judged_as`), which answers it
    as missing: the revision is skipped and the text stays as it was."""
    bound = await _revised_by_the_link_worker(
        monkeypatch, writer, wired, "conflict", None, own=LAPSED
    )
    assert bound["answer"] == ("written", "clear")
    ((_, rows),) = bound["stored"]
    assert rows[0]["reach_removed"] == [LAPSED]
    with label_scope.judged_as(namespace_labels.unattended_loader()):
        whole = await _revised_by_the_link_worker(
            monkeypatch, writer, wired, "conflict", None, own=LAPSED
        )
    assert whole["answer"] == ("skipped", "") and whole["stored"] == []


async def _rewritten_in(
    monkeypatch: pytest.MonkeyPatch, writer_name: str, *, whole: bool = False
) -> dict[str, Any]:
    """What the writer `writer_name` leaves when it rewrites a decision's row of its own
    that carries the lapsed entry, held to the row's hash, as `decision.write_version`
    and `copy_version` write one through memory.set, beside no peer (`_set`). The key's
    heads are read as the store reads them, whatever the scope admits
    (`memory_repo.live_heads_of_key`), and split by the scope the write runs in
    (`labels.split_key`). `whole`: the writer runs inside `label_scope.judged_as`, the
    scope of no principal for every read."""
    import server.memory.store as memory_repo

    own = _reported(LAPSED, memory_type="decision")

    async def heads(identity: Any, memory_key: str, **_: Any) -> list[MemoryRow]:
        return [own] if memory_key == own.memory_key else []

    async def rewrite(value: str) -> Any:
        left: list[Any] = []

        async def write() -> None:
            sha = served_content_sha256(own.value)
            row = _input(value=value, memory_type="decision", if_match_sha256=sha)
            try:
                left.append(await write_mod.handle_memory_set(row))
            except Exception as e:  # noqa: BLE001 — a refusal is what the write leaves
                left.append(e)

        monkeypatch.setattr(memory_repo, "live_heads_of_key", heads)
        unattended = namespace_labels.unattended_loader()
        with label_scope.judged_as(unattended) if whole else nullcontext():
            await _WRITERS[writer_name](monkeypatch, write)
        (out,) = left
        if isinstance(out, Exception):
            raise out
        return out

    return await _set(monkeypatch, "conflict", None, write=rewrite)


@pytest.mark.parametrize("writer_name", list(_WRITERS))
async def test_a_writers_own_decision_that_carries_a_lapsed_entry_is_still_rewritten(
    monkeypatch: pytest.MonkeyPatch, writer_name: str
) -> None:
    """Each decision writer rewrites a decision's row of its own that carries a lapsed
    entry, held to its hash, over that row, with the row's label columns. Fails when the
    writer binds the scope of no principal for every read (`label_scope.judged_as`), which
    answers the row as missing: the write is refused as one over a row changed since."""
    bound = await _rewritten_in(monkeypatch, writer_name)
    assert bound["answer"][:2] == ("clear", "active")
    ((_, rows),) = [(t, r) for t, r in bound["stored"] if t == "loom.memory"]
    assert rows[0]["reach_removed"] == [LAPSED]
    whole = await _rewritten_in(monkeypatch, writer_name, whole=True)
    assert whole["answer"][:2] == ("refused", "HTTPException")
    assert "PRECONDITION_FAILED" in whole["answer"][2]
    assert [t for t, _ in whole["stored"] if t == "loom.memory"] == []


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_store_reads_a_writers_own_row_as_outside_the_binding() -> None:
    """The keyed reads a writer takes of its own row (`memory.get_by_key` before a settle
    moves a decision's row, `memory.get_by_id` before a pipeline's revision), run on
    clickhouse-local as the server sends them, find a row carrying a lapsed entry inside
    the binding. Fails when the binding reaches them: inside `label_scope.judged_as` they
    answer it as missing."""
    memory_id = "00000000-0000-0000-0000-0000000000d1"
    insert = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, memory_type, value, status, version, reach_removed) VALUES"
        f" ('{ORG}', '{NS}', 'extractor', '-', '-', 'decision_deploys', '{memory_id}',"
        f" 'decision', 'Deploys go out on Tuesday', 'active', 1, ['{LAPSED}'])"
    )
    local = clickhouse_local.LocalCH(clickhouse_local.ddl("memory"), insert)
    ident = Identity(org=ORG, namespace=NS, agent="extractor")

    async def found() -> tuple[bool, bool]:
        by_key = await memory_reads.get_by_key(
            ident, "decision_deploys", scope=WHOLE_NAMESPACE, ch=local
        )
        by_id = await memory_reads.get_by_id(
            memory_id, org=ORG, namespace=NS, scope=WHOLE_NAMESPACE, ch=local
        )
        return by_key is not None, by_id is not None

    with _unattended():
        assert await found() == (True, True)
    with label_scope.judged_as(namespace_labels.unattended_loader()):
        assert await found() == (False, False)


async def test_a_settle_moves_a_decisions_row_that_carries_a_lapsed_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A settle of the cascade or the re-derivation worker moves the decision's row to the
    version it settled on over the row it read, held to its hash, when that row carries a
    lapsed entry. Fails when the binding reads the row in the scope of no principal: the
    move is skipped and the row keeps stating the retired version."""
    from server.memory.app import decision, decision_current

    row = MemoryRow(
        memory_id="00000000-0000-0000-0000-0000000000d2",
        org=ORG,
        namespace=NS,
        agent="extractor",
        user_id="-",
        session_id="-",
        memory_key="decision_deploys",
        memory_type="decision",
        value="Deploys go out on Tuesday",
        confidence=1.0,
        version=3,
        pinned=False,
        expires_at=None,
        created_at=update_conflict._NOW,
        reach_removed=[LAPSED],
    )
    moved: list[str] = []

    async def get_by_key(ident: Identity, key: str, **_: Any) -> MemoryRow | None:
        held = await label_scope.scope(ident.org, [ident.namespace])
        return row if key == row.memory_key and label_scope.admits(row, held) else None

    async def set_decision_row(**kw: Any) -> None:
        moved.append(kw["if_match_sha256"])

    async def none(*_: Any, **__: Any) -> Any:
        return None

    async def no_edges(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(decision_current, "get_by_key", get_by_key)
    monkeypatch.setattr(decision_current, "key_edges", no_edges)
    monkeypatch.setattr(decision, "set_decision_row", set_decision_row)
    monkeypatch.setattr("server.memory.app.provenance.carried_pin", none)
    record = SimpleNamespace(valid_at=None, record_id="r-2", source_class="")
    payload = {"category": "deploys", "scenario": "", "outcome": "Deploys go out on Friday"}

    async def move() -> bool:
        return await decision_current._move_row(
            ORG,
            NS,
            row.memory_key,
            record,
            payload,
            {},  # type: ignore[arg-type]
        )

    with _unattended():
        assert await move()
    assert moved == [served_content_sha256(row.value)]
    with label_scope.judged_as(namespace_labels.unattended_loader()):
        assert not await move()


# --- the pinned row that holds the write's key --------------------------------------------


async def _beside_a_pinned_holder(
    monkeypatch: pytest.MonkeyPatch,
    writer_name: str | None,
    value: str,
    removed: str | None,
    *,
    own: bool = False,
) -> tuple[Any, ...]:
    """What a fact worded `value`, written alone (`memory.set`) by the writer `writer_name`,
    leaves beside a pinned row of its key that holds `_HELD` and carries `removed`, under
    another agent (`own`: the write's own row): the real pin guard over the read of the
    row (`test_queued_write_label_scope._holding`). `writer_name` None writes inside the
    scope of no principal for every read (`label_scope.judged_as`)."""
    from tests.unit.test_memory_set_verdict import _wire
    from tests.unit.test_queued_write_label_scope import _HELD, _answer, _holding

    left: list[Any] = []

    async def write() -> None:
        ch, _ = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
        _holding(monkeypatch, ch, "deploy_day", removed, _HELD)
        found = ch.query_all

        async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = await found(sql, params, **kw)
            held = "AS own" in sql and "pinned = 1" in sql
            return [{**r, "own": 1} for r in rows] if own and held else rows

        monkeypatch.setattr(ch, "query_all", query_all)
        try:
            left.append(
                await write_mod.handle_memory_set(_input(memory_key="deploy_day", value=value))
            )
        except Exception as e:  # noqa: BLE001 — a refusal is what the write leaves
            left.append(e)

    if writer_name is None:
        with label_scope.judged_as(namespace_labels.unattended_loader()):
            await write()
    else:
        await _WRITERS[writer_name](monkeypatch, write)
    (out,) = left
    return _answer(out)


@pytest.mark.pinned_holders  # the real guard over its read
@pytest.mark.parametrize("writer_name", list(_WRITERS))
async def test_a_write_beside_a_pinned_key_holder_some_reader_is_not_served_is_refused_whatever_its_text(
    monkeypatch: pytest.MonkeyPatch, writer_name: str
) -> None:
    """Two worlds for a fact each writer writes, worded as the text of a pinned row of its
    key under another agent, which carries an entry lapsed for some of the namespace's
    readers, and worded otherwise: the guard refuses both the same way and names no row,
    as it refuses a request that cannot read the row. Fails when the binding leaves the
    guard's judgement of that row to the plain filter: the row's own text lands, and
    another text is refused naming the row."""
    from tests.unit.test_queued_write_label_scope import _HELD, _HOLDER_ID, _OTHER

    held = await _beside_a_pinned_holder(monkeypatch, writer_name, _HELD, LAPSED)
    other = await _beside_a_pinned_holder(monkeypatch, writer_name, _OTHER, LAPSED)
    assert held == other
    assert held[0] == "refused" and "PINNED_CONFLICT" in held[2]
    assert _HOLDER_ID not in held[2]


@pytest.mark.pinned_holders  # the real guard over its read
async def test_a_pinned_key_holder_every_reader_reads_refuses_a_bound_write_only_another_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the binding hides from the guard a pinned row of the key that every reader
    reads: the row's own text lands beside it, and another text is refused naming it."""
    from tests.unit.test_queued_write_label_scope import _HELD, _HOLDER_ID, _OTHER

    held = await _beside_a_pinned_holder(monkeypatch, "extractor", _HELD, peers.STANDING)
    other = await _beside_a_pinned_holder(monkeypatch, "extractor", _OTHER, peers.STANDING)
    assert held[0] == "written"
    assert other[0] == "refused" and _HOLDER_ID in other[2]


@pytest.mark.pinned_holders  # the real guard over its read
async def test_a_writers_own_pinned_row_that_carries_a_lapsed_entry_is_read_as_outside(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard reads the writer's own pinned row of the key that carries a lapsed entry as
    a write with no caller reads it, so the refusal over it names it. Fails when the
    binding hides the writer's own row from its guard, as the scope of no principal for
    every read does (`label_scope.judged_as`), where the refusal names no row."""
    from tests.unit.test_queued_write_label_scope import _HOLDER_ID, _OTHER

    bound = await _beside_a_pinned_holder(monkeypatch, "extractor", _OTHER, LAPSED, own=True)
    assert bound[0] == "refused" and _HOLDER_ID in bound[2]
    whole = await _beside_a_pinned_holder(monkeypatch, None, _OTHER, LAPSED, own=True)
    assert whole[0] == "refused" and _HOLDER_ID not in whole[2]


# --- the other rows of the key and a restored row's peers --------------------------------


async def _same_key_write(monkeypatch: pytest.MonkeyPatch, hidden: bool) -> tuple[Any, ...]:
    """What the same-key supersession of a bound write leaves under `newest_wins`: the rows
    it retires, those it flags, the write's own flag and its audit rows, beside an older row
    of the key that carries the lapsed entry and outranks the write (`hidden`), or beside
    none (`test_same_key_label_scope`'s harness, under Postgres)."""
    from tests.unit.claims_fake import no_erasure
    from tests.unit.test_auto_resolution import _fake_supersede
    from tests.unit.test_same_key_label_scope import HIDDEN as OLDER
    from tests.unit.test_same_key_label_scope import NEW, SHOWN, _client, _row

    no_erasure(monkeypatch)
    emitted: list[dict[str, Any]] = []
    flagged: list[tuple[str, list[str]]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        emitted.append({"event_type": event_type, **kw})
        return "h"

    async def mark(*, org: str, new_memory_id: str, peer_ids: list[str], namespace: str) -> str:
        flagged.append((new_memory_id, list(peer_ids)))
        return "conflict"

    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr("server.memory.app.conflicts.mark_peers_conflicted", mark)
    rows = [_row(NEW, namespace=NS), _row(SHOWN, namespace=NS)]
    if hidden:
        rows.append(_row(OLDER, namespace=NS, reach_removed=[LAPSED]))
    ch = _client(monkeypatch, "postgres", rows)
    current = {SHOWN: {"source_class": "extracted"}, OLDER: {"source_class": "asserted"}}
    wrote = _fake_supersede(monkeypatch, {SHOWN, OLDER}, current=current)
    landed: set[str] = set()
    new = {**_row(NEW, namespace=NS), "source_class": "extracted"}
    with _unattended():
        retired = await key_supersession.supersede_same_key_rows(
            follows=[],
            org=ORG,
            namespace=NS,
            new_rows=[new],
            ch=ch,
            policy="newest_wins",
            flagged=landed,
        )
    return retired, wrote, flagged, landed, emitted


async def test_a_bound_same_key_write_beside_a_row_some_reader_is_not_served_leaves_what_it_leaves_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds under `newest_wins`, the key holding an older row that carries an entry
    lapsed for some of the namespace's readers and outranks the write, and holding none:
    the write retires the same row, flags nothing and records the same in both. Fails when
    its same-key read takes that row: the write would be flagged `conflicted` beside it
    and its refusal record would name it."""
    from tests.unit.test_same_key_label_scope import HIDDEN as OLDER
    from tests.unit.test_same_key_label_scope import SHOWN

    hidden = await _same_key_write(monkeypatch, hidden=True)
    missing = await _same_key_write(monkeypatch, hidden=False)
    assert hidden == missing
    assert missing[:4] == (1, [SHOWN], [], set())
    assert OLDER not in repr(hidden)


async def test_a_bound_restore_comes_back_as_beside_no_peer_some_reader_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cascade's restore of a decision retired while in conflict comes back `active`
    when the peer still in conflict with it carries a lapsed entry, as when no peer is, and
    `conflicted` beside a peer every reader reads. Fails when the restore reads its peer
    with the plain filter: it comes back `conflicted` beside the hidden row."""
    from server.memory.app import restore

    restored = MemoryRow(
        memory_id="00000000-0000-0000-0000-0000000000d3",
        org=ORG,
        namespace=NS,
        agent="extractor",
        user_id="-",
        session_id="-",
        memory_key="decision_deploys",
        memory_type="decision",
        value="Deploys go out on Tuesday",
        confidence=1.0,
        version=3,
        pinned=False,
        expires_at=None,
        created_at=update_conflict._NOW,
        status="conflicted",
        conflict_with=[update_conflict._ID_P],
    )

    def peer(removed: str) -> MemoryRow:
        return restored.model_copy(
            update={
                "memory_id": update_conflict._ID_P,
                "memory_key": "decision_release",
                "conflict_with": [restored.memory_id],
                "reach_removed": [removed] if removed else [],
            }
        )

    async def standing(removed: str | None) -> str:
        if removed is not None:
            monkeypatch.setattr("server.memory.store.get_by_id", _label_honest(peer(removed)))
        else:
            monkeypatch.setattr("server.memory.store.get_by_id", _label_honest(restored))
        with _unattended():
            return await restore._standing(restored, "conflicted", ch=None)

    assert await standing(LAPSED) == await standing(None) == "active"
    assert await standing("") == "conflicted"
