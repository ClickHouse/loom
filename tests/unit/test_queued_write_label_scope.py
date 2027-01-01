"""A write that runs in no request is judged beside only the rows every reader of its
namespace reads.

The extraction queue replays a deferred `memory.set_from_messages` (`defer`, or an agent on
the operator's `extraction_defer_agents` list) with no token bound, and the observe worker
replays a session's observations the same way. Each reads the namespace's rows to judge
its facts through `label_scope.scope`: the conflict check's peers, the versions of the keys
a batch writes (`labels.key_pairs`), the existing memories the extractor is shown and,
under `newest_wins`, the rows of a same-key write's key. A row that carries a removal entry
whose rule lapsed is served only to a reader the gate admits to the removed namespace. Both
replays are judged as no principal (`namespace_labels.unattended_loader`), whoever asked for
the write, so neither retires, flags, supersedes or names such a row, nor answers the
asker's row `conflicted` beside it, whether the asker holds the entry or not. No identity is
stored for the replay, so none can widen it. With auth off every caller reads every row,
and so does the replay.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope
from server.core.label_scope import LabelScope, Primitives, Removal
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_bulk import MemorySetFromMessagesInput, _Message
from server.memory.app import extraction_queue, observe_replay
from server.memory.app.extract import handler
from server.settings import settings
from tests.unit.principals import acting_as, principal
from tests.unit.test_write_verdict_readable_peers import _CASES, LAPSED, NS, STANDING, _set

ORG = "test"  # the org the memory.set harness writes to
# A row of the namespace carrying the lapsed entry, one carrying the entry whose rule
# holds, and one carrying none.
HIDDEN = {"namespace": NS, "reach_removed": [LAPSED]}
KEPT = ({"namespace": NS, "reach_removed": [STANDING]}, {"namespace": NS, "reach_removed": []})


@pytest.fixture(autouse=True)
def labels(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org's removals: the namespace's rows may carry an entry for `s`, whose rule
    lapsed, and one for `q`, whose rule holds. The gate admits a principal to a namespace
    its claims name, so a request's own scope serves the hidden row to a token that names
    `s`. No loader is installed, as in the workers child."""

    async def removals(org: str) -> namespace_labels._Removals:
        entries = tuple(Removal(NS, removed, 0, "default_label") for removed in ("s", "q"))
        return namespace_labels._Removals(entries)

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives(default_label={n: ("q",) for n in names if n not in ("q", "s")})

    async def gate_reads(auth: Any, org: str, namespace: str) -> bool:
        return namespace in auth.namespaces

    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)
    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(settings, "auth_required", True)


def _token(*namespaces: str) -> Any:
    """A writer token of the org whose claims name `namespaces`."""
    return principal(
        "writer",
        org=ORG,
        namespaces=(NS, *namespaces),
        token_id="t-1",
        issued_at=int(time.time()) - 60,
    )


HOLDER = _token("s")  # the gate admits it to `s`: a request of its own reads the hidden row
LACKING = _token()  # it does not
# Whoever queued the request: a holder of the lapsed entry, a token that lacks it, and none.
ENQUEUERS = {"holder": HOLDER, "lacking": LACKING, "no_token": None}


def _queued(auth: Any, **request: Any) -> dict[str, Any]:
    """The queue row of a deferred capture `auth` sent, with `request`'s fields."""
    capture = MemorySetFromMessagesInput(
        org=ORG,
        namespace=NS,
        agent="cursor",
        messages=[{"role": "user", "content": "Deploys happen on Tuesday"}],
        defer=True,
        **request,
    )
    with acting_as(auth):
        payload, _, _ = extraction_queue.payload_for(capture, scope=WHOLE_NAMESPACE)
    return {"org": ORG, "namespace": NS, "payload": payload}


async def _replayed_scope(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> LabelScope:
    """The label scope the replay of `row` reads the namespace's rows in."""
    seen: list[LabelScope] = []

    async def replay(request: Any, **_: Any) -> Any:
        seen.append(await label_scope.scope(request.org, [request.namespace]))
        return SimpleNamespace(written=[])

    monkeypatch.setattr(handler, "replay_extraction", replay)
    await extraction_queue.replay_row(row)
    (scope,) = seen
    return scope


def _reads_hidden(scope: LabelScope) -> bool:
    """Whether `scope` serves the hidden row, as a same-key read takes the scope (over the
    namespace's own rows). A write's peers never include it (`beside_write`), and the rows
    every reader reads are served whoever asks."""
    assert not label_scope.admits(HIDDEN, label_scope.beside_write(scope, 0))
    assert all(label_scope.admits(row, scope) for row in KEPT)
    return label_scope.admits(HIDDEN, label_scope.without_shadows(scope))


# --- the queue's replay -----------------------------------------------------------------


async def test_a_request_of_a_holder_reads_the_hidden_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """The harness's own check: in a request, the holder's scope serves the hidden row and
    the other token's does not, so each replay case below compares against a scope that
    would have served it."""
    loader = namespace_labels.principal_loader
    assert _reads_hidden(await loader((HOLDER,))(ORG, (NS,)))
    assert not _reads_hidden(await loader((LACKING,))(ORG, (NS,)))


@pytest.mark.parametrize("enqueuer", list(ENQUEUERS))
async def test_a_replay_reads_what_every_reader_reads_whoever_queued_it(
    monkeypatch: pytest.MonkeyPatch, enqueuer: str
) -> None:
    """Fails when a replay reads a row whose removal lapsed, as a request with no caller
    reads every row: for whoever queued the request, a holder of the entry too, it reads
    only the rows every reader of the namespace reads."""
    scope = await _replayed_scope(monkeypatch, _queued(ENQUEUERS[enqueuer]))
    assert not _reads_hidden(scope)


async def test_with_auth_off_a_replay_reads_every_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a replay on a server without sign-in, where every caller reads every row,
    hides a row from the write."""
    row = _queued(None)
    monkeypatch.setattr(settings, "auth_required", False)
    scope = await _replayed_scope(monkeypatch, row)
    assert scope == LabelScope(targets=(NS,))


# --- what the write leaves, in two worlds -------------------------------------------------


async def _queued_write(
    monkeypatch: pytest.MonkeyPatch, auth: Any, verdict: str, removed: str | None
) -> dict[str, Any]:
    """What a write of `verdict`'s case leaves when the replay of a request `auth` queued
    makes it (`test_write_verdict_readable_peers._set`, the real conflict check), beside a
    peer carrying `removed` (None: no such row)."""
    left: list[dict[str, Any]] = []

    async def replay(request: Any, **_: Any) -> Any:
        left.append(await _set(monkeypatch, verdict, removed))
        return SimpleNamespace(written=[])

    row = _queued(auth)
    monkeypatch.setattr(handler, "replay_extraction", replay)
    await extraction_queue.replay_row(row)
    (out,) = left
    return out


@pytest.mark.parametrize("enqueuer", list(ENQUEUERS))
@pytest.mark.parametrize("verdict", list(_CASES))
async def test_a_replayed_write_beside_a_row_some_reader_is_not_served_leaves_what_it_leaves_without_it(
    monkeypatch: pytest.MonkeyPatch, verdict: str, enqueuer: str
) -> None:
    """Two worlds, the namespace holding a peer that carries an entry lapsed for some of
    its readers, and holding none: the replayed write leaves the same in both, its answer
    and status, stored row, receipts, evidence and flags, whoever queued it. Fails when the
    verdict is reached on that peer, which a replay with no caller reads."""
    hidden = await _queued_write(monkeypatch, ENQUEUERS[enqueuer], verdict, LAPSED)
    missing = await _queued_write(monkeypatch, ENQUEUERS[enqueuer], verdict, None)
    assert hidden == missing
    assert missing["answer"][0] == "clear"
    assert not missing["flagged"]


# --- same-key supersession ------------------------------------------------------------------


async def _same_key_write(
    monkeypatch: pytest.MonkeyPatch, auth: Any, hidden: bool
) -> tuple[Any, ...]:
    """What the same-key supersession of a write the replay of a request `auth` queued makes
    leaves under `newest_wins`: the rows it retires, those it flags, the write's own flag
    and its audit rows, beside an older row of the key that carries the lapsed entry and
    outranks the write (`hidden`), or beside none (`test_same_key_label_scope`'s harness,
    under Postgres)."""
    from server.memory.app import key_supersession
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
    retired: list[int] = []

    async def replay(request: Any, **_: Any) -> Any:
        new = {**_row(NEW, namespace=NS), "source_class": "extracted"}
        retired.append(
            await key_supersession.supersede_same_key_rows(
                follows=[],
                org=ORG,
                namespace=NS,
                new_rows=[new],
                ch=ch,
                policy="newest_wins",
                flagged=landed,
            )
        )
        return SimpleNamespace(written=[])

    monkeypatch.setattr(handler, "replay_extraction", replay)
    await extraction_queue.replay_row(_queued(auth))
    return retired, wrote, flagged, landed, emitted


@pytest.mark.parametrize("enqueuer", ["holder", "lacking"])
async def test_a_replayed_same_key_write_beside_a_row_some_reader_is_not_served_leaves_what_it_leaves_without_it(
    monkeypatch: pytest.MonkeyPatch, enqueuer: str
) -> None:
    """Two worlds under `newest_wins`, the key holding an older row that carries an entry
    lapsed for some of the namespace's readers and outranks the write, and holding none:
    the replay retires the same row, flags nothing and records the same in both, whoever
    queued it, a holder of the entry too. Fails when the replay's same-key read takes that
    row, which a replay with no caller reads: the write would answer `conflicted` and its
    refusal record would name the row."""
    from tests.unit.test_same_key_label_scope import HIDDEN as OLDER
    from tests.unit.test_same_key_label_scope import SHOWN

    hidden = await _same_key_write(monkeypatch, ENQUEUERS[enqueuer], hidden=True)
    missing = await _same_key_write(monkeypatch, ENQUEUERS[enqueuer], hidden=False)
    assert hidden == missing
    assert missing[:4] == ([1], [SHOWN], [], set())
    assert OLDER not in repr(hidden)


# --- the batch a replay writes --------------------------------------------------------------


async def _batched(monkeypatch: pytest.MonkeyPatch, auth: Any, removed: str | None) -> Any:
    """How the replay of a deferred capture `auth` queued writes its one extracted fact,
    through the real `replay_extraction`, pipeline and `bulk_labels.write_extracted`, over
    a key whose live version in the target carries `removed` (None: the key holds none):
    the key's versions as `labels.key_pairs` split them, and whether the fact went to the
    batch path (`bulk_set.handle_memory_bulk_set`) or was written alone under its label
    scope (`bulk_labels.write_labelled`)."""
    import server.memory.app.pipeline as pipe
    import server.memory.store as memory_repo
    from server.memory.api.models_bulk import MemoryBulkSetOutput, _BulkSetResult
    from server.memory.app import bulk_labels, bulk_set, labels
    from tests.unit.test_extraction_queue import StubCH
    from tests.unit.test_set_from_messages_fail_closed import _stub_projections

    ch = StubCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(handler, "get_client", lambda: ch)
    _stub_projections(monkeypatch)
    head = {
        "org": ORG,
        "namespace": NS,
        "agent": "cursor",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "deploy_day",
        "memory_id": "00000000-0000-0000-0000-0000000000c3",
        "version": 3,
        "label_set_id": 0,
        "reach_removed": [removed] if removed else [],
        "input_namespaces": [],
        "actor": "sa:other",
    }

    async def extracted(state: Any, config: Any) -> Any:
        state.extracted_facts = [{"key": "deploy_day", "value": "Deploys happen on Tuesday."}]
        return state

    async def heads(keys: list[tuple[str, ...]], **_: Any) -> dict[Any, dict[str, Any]]:
        return {k: head for k in keys if removed is not None and k[1] == NS}

    split: list[Any] = []
    real_pairs = labels.key_pairs

    async def key_pairs(identity: Any, keys: list[str]) -> Any:
        split.append(await real_pairs(identity, keys))
        return split[-1]

    went: list[str] = []

    async def batch(input: Any, **_: Any) -> MemoryBulkSetOutput:
        went.append("batch")
        written = [_BulkSetResult(memory_key=e.memory_key, version=4) for e in input.entries]
        return MemoryBulkSetOutput(written=written)

    async def alone(input: Any, **_: Any) -> Any:
        went.append("alone")
        written = [_BulkSetResult(memory_key=e.memory_key, version=4) for e in input.entries]
        return bulk_labels.Labelled(MemoryBulkSetOutput(written=written), [None], None)

    monkeypatch.setitem(pipe._REGISTRY, "loom.llm_extract", extracted)
    monkeypatch.setattr(memory_repo, "label_heads_by_identity_keys", heads)
    monkeypatch.setattr(labels, "key_pairs", key_pairs)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    monkeypatch.setattr(bulk_labels, "write_labelled", alone)
    steps = [{"step_id": "loom.llm_extract"}, {"step_id": "loom.bulk_write"}]
    await extraction_queue.replay_row(_queued(auth, pipeline_steps=steps))
    ((pair,),) = [list(p.values()) for p in split] or [[None]]
    (path,) = went
    return pair, path


@pytest.mark.parametrize("enqueuer", ["holder", "lacking"])
async def test_a_replayed_batch_writes_a_fact_over_a_version_some_reader_is_not_served_alone(
    monkeypatch: pytest.MonkeyPatch, enqueuer: str
) -> None:
    """Fails when the replay's read of its keys' live versions (`labels.key_pairs`) serves
    it a version whose removal lapsed, as a replay with no caller is served every version:
    the batch path, which reads the key with no label scope, would compare the fact with
    that version and retire it. Whoever queued the request, a holder of the entry too, the
    version is hidden from the replay and the fact is written alone, compared with no
    version it is not served. Over a version every reader reads, the fact goes to the
    batch."""
    auth = ENQUEUERS[enqueuer]
    pair, path = await _batched(monkeypatch, auth, LAPSED)
    assert (pair.served, len(pair.hidden), path) == (None, 1, "alone")
    pair, path = await _batched(monkeypatch, auth, STANDING)
    assert (pair.served is not None, pair.hidden, path) == (True, (), "batch")


# --- the existing memories the extractor is shown -------------------------------------------


async def test_the_default_pipeline_reads_the_existing_memories_under_the_bound_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The replay runs the default pipeline in a process with no loader installed, inside
    the binding: the existing-memory search loads its label scope from the binding, so its
    legs render the removal condition, and the step records no `fetch_existing_failed`. Fails
    when a leg reads a query whose scope was never loaded there, which the binding refuses,
    so the extractor would be shown no existing memory."""
    import server.memory.app.pipeline as pipe
    from server.memory.app.retrieval import search
    from tests.unit.test_extraction_queue import StubCH
    from tests.unit.test_set_from_messages_fail_closed import _stub_projections

    ch = StubCH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(handler, "get_client", lambda: ch)
    monkeypatch.setattr(search, "_default_client", lambda: ch)
    _stub_projections(monkeypatch)

    class _Embedder:
        model_name = "fake"
        dim = 2

        async def embed(self, text: str) -> list[float]:
            return [0.1, 0.2]

    monkeypatch.setattr("server.embedding.get_embedder", lambda: _Embedder())
    monkeypatch.setattr("server.memory.app.handlers.get_embedder", lambda: _Embedder())
    seen: list[Any] = []

    async def extracted(state: Any, config: Any) -> Any:
        seen.append((list(state.errors), list(state.existing_memories)))
        state.extracted_facts = []
        return state

    labelled = search.labelled
    scopes: list[LabelScope] = []

    async def loads(q: Any) -> Any:
        scopes.append((out := await labelled(q)).label)
        return out

    monkeypatch.setitem(pipe._REGISTRY, "loom.llm_extract", extracted)
    monkeypatch.setattr(search, "labelled", loads)
    await extraction_queue.replay_row(_queued(HOLDER))
    ((errors, existing),) = seen
    assert not [e for e in errors if e.startswith("fetch_existing_failed")], errors
    assert existing == []
    assert scopes and not any(_reads_hidden(scope) for scope in scopes)
    assert any("reach_removed" in sql for sql, _ in ch.query_all_calls)


# --- the observe worker's replay -----------------------------------------------------------


async def _observed_write(
    monkeypatch: pytest.MonkeyPatch, verdict: str, removed: str | None
) -> dict[str, Any]:
    """What a write of `verdict`'s case leaves when the observe worker's replay of a session
    makes it, beside a peer carrying `removed` (None: no such row)."""
    left: list[dict[str, Any]] = []

    async def replay(request: Any, **_: Any) -> Any:
        left.append(await _set(monkeypatch, verdict, removed))
        return SimpleNamespace(written=[])

    monkeypatch.setattr(handler, "replay_extraction", replay)
    session = {"org": ORG, "namespace": NS, "agent": "cursor", "user_id": "-", "session_id": "s"}
    turn = _Message(role="user", content="[command_run] tool=Bash\noutput: 1 failed")
    await observe_replay._extract_replay(session, [turn], "")
    (out,) = left
    return out


@pytest.mark.parametrize("verdict", list(_CASES))
async def test_an_observed_write_beside_a_row_some_reader_is_not_served_leaves_what_it_leaves_without_it(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """Two worlds for the observe worker: the write leaves the same beside the hidden peer
    as beside none. Fails when the verdict is reached on that peer."""
    hidden = await _observed_write(monkeypatch, verdict, LAPSED)
    missing = await _observed_write(monkeypatch, verdict, None)
    assert hidden == missing
    assert missing["answer"][0] == "clear"


async def test_the_observe_worker_reads_what_every_reader_of_the_namespace_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the observe worker's replay reads a row that some reader of the namespace
    is not served."""
    seen: list[LabelScope] = []

    async def replay(request: Any, **_: Any) -> Any:
        seen.append(await label_scope.scope(request.org, [request.namespace]))
        return SimpleNamespace(written=[])

    monkeypatch.setattr(handler, "replay_extraction", replay)
    session = {"org": ORG, "namespace": NS, "agent": "cursor", "user_id": "-", "session_id": "s"}
    turn = _Message(role="user", content="[command_run] tool=Bash\noutput: 1 failed")
    await observe_replay._extract_replay(session, [turn], "")
    (scope,) = seen
    assert not _reads_hidden(scope)
