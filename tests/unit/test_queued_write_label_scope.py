"""A write that runs in no request is judged in the label scope of whoever asked for it.

The extraction queue replays a deferred `memory.set_from_messages` (`defer`, or an agent on
the operator's `extraction_defer_agents` list) with no token bound, and the observe worker
replays a session's observations the same way. Each reads the namespace's rows to judge
its facts through `label_scope.scope`: the conflict check's peers, the versions of the keys
a batch writes (`labels.key_pairs`) and, under `newest_wins`, the rows of a same-key
write's key. A row that carries a removal entry whose rule lapsed is served only to a
reader the gate admits to the removed namespace, so neither replay retires, flags or names
it for an asker that reader is not, nor answers that asker's row `conflicted` beside it.

A queued request keeps the claims of the token that queued it, or of the one that retried
it last (`memory.extraction_retry_mine`), and its replay reads in the label scope those
claims read when it runs: the removals and the gate are read then, so a grant revoked since
applies. Under the Postgres authority the claims ride in the job's request and are cleared
with it. A request that kept none (one build N-1 queued, one an end user's token made, one
whose audience narrowed what it read), a token that would be refused now (expired,
revoked, its person deprovisioned, its account state unread), and the observe worker,
which keeps no token, are judged as no principal: they read only the rows every reader of
the namespace reads. With auth off every caller reads every row, and so does the replay.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import deferred_reader, jwt, namespace_labels, reach, revocation
from server.core import label_scope
from server.core.label_scope import LabelScope, Primitives, Removal
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_bulk import MemorySetFromMessagesInput, _Message
from server.memory.app import extraction_queue, observe_replay
from server.memory.app.extract import handler
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.principals import acting_as, principal
from tests.unit.test_write_verdict_readable_peers import _CASES, LAPSED, NS, STANDING, _set

ORG = "test"  # the org the memory.set harness writes to
# A row of the namespace carrying the lapsed entry, one carrying the entry whose rule
# holds, and one carrying none.
HIDDEN = {"namespace": NS, "reach_removed": [LAPSED]}
KEPT = ({"namespace": NS, "reach_removed": [STANDING]}, {"namespace": NS, "reach_removed": []})
# The namespaces the gate no longer admits a principal to, whatever its claims name.
_REVOKED: set[str] = set()


@pytest.fixture(autouse=True)
def labels(monkeypatch: pytest.MonkeyPatch) -> None:
    """The org's removals: the namespace's rows may carry an entry for `s`, whose rule
    lapsed, and one for `q`, whose rule holds. The gate admits a principal to a namespace
    its claims name and `_REVOKED` does not. No loader is installed, as in the workers
    child, and the revocation list is read and names no token."""

    async def removals(org: str) -> namespace_labels._Removals:
        entries = tuple(Removal(NS, removed, 0, "default_label") for removed in ("s", "q"))
        return namespace_labels._Removals(entries)

    async def primitives(org: str, names: Any) -> Primitives:
        return Primitives(default_label={n: ("q",) for n in names if n not in ("q", "s")})

    async def gate_reads(auth: Any, org: str, namespace: str) -> bool:
        return namespace in auth.namespaces and namespace not in _REVOKED

    async def admitted(auth: Any, *, org: str | None = None) -> None:
        return None

    _REVOKED.clear()
    monkeypatch.setattr(namespace_labels, "_removals", removals)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "_gate_reads", gate_reads)
    monkeypatch.setattr(label_scope, "_loader", None)
    monkeypatch.setattr(revocation, "loaded", lambda: True)
    monkeypatch.setattr(revocation, "snapshot_age_seconds", lambda: 0.0)
    monkeypatch.setattr(jwt, "check_admitted", admitted)
    monkeypatch.setattr(settings, "auth_required", True)


def _token(*namespaces: str, **fields: Any) -> Any:
    """A writer token of the org whose claims name `namespaces`."""
    fields = {"token_id": "t-1", "issued_at": int(time.time()) - 60, **fields}
    return principal("writer", org=ORG, namespaces=(NS, *namespaces), **fields)


HOLDER = _token("s")  # the gate admits it to `s`: it reads the hidden row
LACKING = _token()  # it does not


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


async def test_a_replay_reads_the_rows_the_token_that_queued_it_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a replay reads a row whose removal lapsed for a token that is not admitted
    to the removed namespace (every row, as a request with no caller reads), or hides it
    from one that is."""
    assert not _reads_hidden(await _replayed_scope(monkeypatch, _queued(LACKING)))
    assert _reads_hidden(await _replayed_scope(monkeypatch, _queued(HOLDER)))


async def test_a_grant_revoked_after_the_request_was_queued_applies_at_its_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when what the enqueuer held when it queued the request decides the replay: the
    gate is asked when the replay runs."""
    row = _queued(HOLDER)
    _REVOKED.add("s")
    assert not _reads_hidden(await _replayed_scope(monkeypatch, row))


# What `jwt.check_admitted` raises for a token verification would refuse now: its person
# deprovisioned or consent withdrawn, or an account state this process cannot read.
_NOT_ADMITTED = {
    "deprovisioned": jwt.TokenError("the person is deprovisioned", reason="deprovisioned"),
    "account_state_unread": jwt.AuthUnavailable("the account state is unread"),
}


@pytest.mark.parametrize(
    "case",
    [
        "queued_by_n_minus_1",
        "revoked",
        "expired",
        "unread_list",
        "unknown_claims",
        *_NOT_ADMITTED,
    ],
)
async def test_a_replay_whose_token_cannot_be_judged_reads_what_every_reader_reads(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when a replay whose enqueuer cannot be judged now reads a row that some reader
    of the namespace is not served: a row build N-1 queued keeps no claims, a token revoked
    or expired since would be refused, a revocation list this process has not read judges
    nothing, claims of another set cannot be read whole, and a token whose person is
    deprovisioned, or whose account state cannot be read, is not admitted. Each is judged
    as no principal, even where the token was admitted to the removed namespace."""
    row = _queued(_token("s", expires_at=int(time.time()) - 1) if case == "expired" else HOLDER)
    payload = json.loads(row["payload"])
    if case == "queued_by_n_minus_1":
        del payload["enqueuer_claims"]
    elif case == "unknown_claims":
        payload["enqueuer_claims"]["narrowing_claim_of_a_later_build"] = True
    elif case == "revoked":
        monkeypatch.setattr(revocation, "is_revoked", lambda key, **_: key == "t-1")
    elif case == "unread_list":
        monkeypatch.setattr(revocation, "loaded", lambda: False)
    elif case in _NOT_ADMITTED:

        async def refused(auth: Any, *, org: str | None = None) -> None:
            raise _NOT_ADMITTED[case]

        monkeypatch.setattr(jwt, "check_admitted", refused)
    row["payload"] = json.dumps(payload)
    assert not _reads_hidden(await _replayed_scope(monkeypatch, row))


# A request's audience that narrows what its token reads, as a group audience does.
_NARROWED = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


@pytest.mark.parametrize("case", ["end_user", "narrowed_audience"])
async def test_a_request_its_replay_cannot_read_as_keeps_no_claims(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when a request keeps claims its replay must not read by: an end user's token,
    which is judged only at its request (`jwt.refusal_now`), and a request whose audience
    narrowed what its token reads, since the replay binds no audience and would read as
    the whole token. Each keeps none and is judged as no principal."""
    if case == "end_user":
        row = _queued(_token("s", subject="user:ada", service_account=False))
    else:
        with reach.bound(_NARROWED, metered=False):
            row = _queued(HOLDER)
    assert "enqueuer_claims" not in json.loads(row["payload"])
    assert not _reads_hidden(await _replayed_scope(monkeypatch, row))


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


@pytest.mark.parametrize("verdict", list(_CASES))
async def test_a_replayed_write_beside_a_row_its_enqueuer_is_not_served_leaves_what_it_leaves_without_it(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """Two worlds, the namespace holding a peer that carries an entry lapsed for the
    enqueuer, and holding none: the replayed write leaves the same in both, its answer and
    status, stored row, receipts, evidence and flags. Fails when the verdict is reached on
    that peer, which a replay with no caller reads."""
    hidden = await _queued_write(monkeypatch, LACKING, verdict, LAPSED)
    missing = await _queued_write(monkeypatch, LACKING, verdict, None)
    assert hidden == missing
    assert missing["answer"][0] == "clear"
    assert not missing["flagged"]


async def test_a_replay_of_a_request_build_n_minus_1_queued_is_judged_beside_no_hidden_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a replay whose request keeps no claims is judged beside the hidden row."""
    hidden = await _queued_write(monkeypatch, None, "conflict", LAPSED)
    missing = await _queued_write(monkeypatch, None, "conflict", None)
    assert hidden == missing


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
    """Two worlds for the observe worker, which keeps no token of the session's writer:
    the write leaves the same beside the hidden peer as beside none. Fails when the verdict
    is reached on that peer."""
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


# --- the claims a queued request keeps ------------------------------------------------------


def test_a_queued_request_keeps_its_token_s_claims_whole() -> None:
    """Fails when a claim of the token is lost between the enqueue and the replay (the
    replay would judge a narrower token as a wider one), or when the signing key is kept."""
    from dataclasses import fields, replace

    auth = _token("s", ns_roles=((NS, "writer"),), read_scope="own_user", act="sa:bot")
    payload = json.loads(_queued(auth)["payload"])
    kept = payload["enqueuer_claims"]
    assert "signing_authority" not in kept
    back = deferred_reader.claims_of(kept)
    assert back is not None
    want = replace(auth, signing_authority=None)
    assert {f.name: getattr(back, f.name) for f in fields(back)} == {
        f.name: getattr(want, f.name) for f in fields(want)
    }
    # The request the replay rebuilds carries none of it.
    assert (
        "enqueuer_claims"
        not in extraction_queue.rebuild_input({"payload": json.dumps(payload)}).model_dump()
    )


# --- under the Postgres authority -----------------------------------------------------------


async def test_a_job_keeps_the_claims_in_its_request_and_clears_them_with_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a job keeps the claims beside its request, where they outlive the
    transcript once the job is done, or when the replay of a claimed job reads them back
    otherwise than the queue row's payload holds them."""
    for auth, reads in ((LACKING, False), (HOLDER, True)):
        row = _queued(auth)
        stored = json.loads(row["payload"])
        job = SimpleNamespace(payload=extraction_queue._job_payload(stored, "-"), user_id="-")
        assert "enqueuer_claims" not in job.payload
        assert job.payload["users"]["-"]["enqueuer_claims"] == stored["enqueuer_claims"]
        claimed = {**row, "payload": extraction_queue._stored_payload(job.payload, "-")}
        assert json.loads(claimed["payload"]) == stored
        assert _reads_hidden(await _replayed_scope(monkeypatch, claimed)) is reads
        assert "enqueuer_claims" not in json.dumps(extraction_queue._cleared(job))


# --- a retry --------------------------------------------------------------------------------

RETRIER = _token("s", token_id="t-2")  # a fresh token of the enqueuer's, admitted to `s`


def _failed(payload: str) -> str:
    """The insert of a failed queue row holding `payload`."""
    text = payload.replace("\\", "\\\\").replace("'", "\\'")
    return (
        "INSERT INTO loom.memory_extraction_queue (org, namespace, agent, user_id, session_id,"
        " queue_id, payload, message_count, content_chars, status, version) VALUES"
        f" ('{ORG}', '{NS}', 'cursor', '-', '-', 'q1', '{text}', 1, 25, 'failed', 1)"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("narrowed", [False, True], ids=["retried", "retried_narrowed"])
async def test_a_retry_is_replayed_as_the_token_that_retried_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, narrowed: bool
) -> None:
    """Fails when `memory.extraction_retry_mine` leaves the claims the request kept: a
    request queued under a token that has expired since would be replayed as no principal
    though its owner retried it under a live one, and a retry whose audience narrowed what
    it reads would be replayed as the whole token. The retry stores the retrying token's
    claims, none under a narrowed audience, and leaves the rest of the payload as it was."""
    from server.llm import customer
    from tests.unit.test_extraction_retry_mine import _MutationCH

    async def on(org: str) -> bool:
        return False

    monkeypatch.setattr(customer, "switched_off", on)
    queued = _queued(_token("s", expires_at=int(time.time()) - 1))
    ch = _MutationCH(tmp_path / "ch", _failed(queued["payload"]))
    by = json.loads(queued["payload"])["enqueued_by"]
    with acting_as(RETRIER), reach.bound(_NARROWED if narrowed else reach.Reach(org=ORG)):
        retried = await extraction_queue.requeue_own_failed(
            org=ORG,
            namespace=NS,
            queue_ids=["q1"],
            enqueued_by=by,
            scope=WHOLE_NAMESPACE,
            max_attempts=3,
            ch=ch,
        )
    assert retried.requeued == ["q1"]
    (row,) = ch.stored()
    payload = json.loads(row["payload"])
    want = None if narrowed else json.loads(json.dumps(deferred_reader.kept(RETRIER)))
    assert payload.pop("enqueuer_claims") == want
    before = json.loads(queued["payload"])
    del before["enqueuer_claims"]
    assert payload == before
    assert _reads_hidden(await _replayed_scope(monkeypatch, row)) is not narrowed


@pytest.mark.parametrize("narrowed", [False, True], ids=["retried", "retried_narrowed"])
async def test_a_retried_job_takes_the_claims_of_the_token_that_retried_it(
    monkeypatch: pytest.MonkeyPatch, narrowed: bool
) -> None:
    """Under the Postgres authority: fails when the retry's statement is not handed the
    retrying token's claims, none under a narrowed audience, to put in the job's request."""
    import uuid

    from server.core import pg
    from server.llm import customer
    from server.memory.store import pg_extraction_jobs as pg_jobs

    job = uuid.uuid4()
    sent: list[tuple[Any, ...]] = []

    async def own(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"id": job, "state": "failed", "past_last_day": False}]

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, *args))
        return [{"id": job}]

    async def on(org: str) -> bool:
        return False

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_jobs, "own_status", own)
    monkeypatch.setattr(customer, "switched_off", on)
    with acting_as(RETRIER), reach.bound(_NARROWED if narrowed else reach.Reach(org=ORG)):
        retried = await extraction_queue.requeue_own_failed(
            org=ORG,
            namespace=NS,
            queue_ids=[job.hex],
            enqueued_by="sa:writer",
            scope=WHOLE_NAMESPACE,
            max_attempts=3,
        )
    assert retried.requeued == [job.hex]
    ((sql, *args),) = sent
    assert sql == pg_jobs._RETRY
    assert "ARRAY['users', j.user_id, 'enqueuer_claims']" in sql
    assert args[-1] == (None if narrowed else deferred_reader.kept(RETRIER))


# --- same-key supersession ------------------------------------------------------------------


async def _same_key_write(
    monkeypatch: pytest.MonkeyPatch, auth: Any, hidden: bool
) -> tuple[Any, ...]:
    """What the same-key supersession of a replayed write leaves under `newest_wins`: the
    rows it retires, those it flags, the write's own flag and its audit rows, beside an
    older row of the key that carries the lapsed entry and outranks the write (`hidden`),
    or beside none (`test_same_key_label_scope`'s harness, under Postgres)."""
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


async def test_a_replayed_same_key_write_beside_a_row_its_enqueuer_is_not_served_leaves_what_it_leaves_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds under `newest_wins`, the key holding an older row that carries an entry
    lapsed for the enqueuer and outranks the write, and holding none: the replay retires
    the same row, flags nothing and records the same in both. Fails when the replay's
    same-key read takes that row, which a replay with no caller reads: the write would
    answer `conflicted` and its refusal record would name the row. A holder of the entry
    is judged beside it."""
    from tests.unit.test_same_key_label_scope import HIDDEN as OLDER
    from tests.unit.test_same_key_label_scope import NEW, SHOWN

    hidden = await _same_key_write(monkeypatch, LACKING, hidden=True)
    missing = await _same_key_write(monkeypatch, LACKING, hidden=False)
    assert hidden == missing
    assert missing[:4] == ([1], [SHOWN], [], set())
    assert OLDER not in repr(hidden)
    held = await _same_key_write(monkeypatch, HOLDER, hidden=True)
    assert held[2:4] == ([(NEW, [OLDER])], {NEW})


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


async def test_a_replayed_batch_splits_its_keys_versions_in_its_enqueuer_s_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the replay's read of its keys' live versions (`labels.key_pairs`) serves
    it a version whose removal lapsed for its enqueuer, as a replay with no caller is
    served every version: the batch path, which reads the key with no label scope, would
    compare the fact with that version and retire it. A request by that enqueuer's token
    writes such a fact alone, compared with no version it is not served; so does its
    replay. A holder of the entry is served the version, and the fact goes to the batch, as
    it does where no version carries the entry."""
    pair, path = await _batched(monkeypatch, LACKING, LAPSED)
    assert (pair.served, len(pair.hidden), path) == (None, 1, "alone")
    pair, path = await _batched(monkeypatch, HOLDER, LAPSED)
    assert (pair.served is not None, pair.hidden, path) == (True, (), "batch")
    pair, path = await _batched(monkeypatch, LACKING, STANDING)
    assert (pair.served is not None, pair.hidden, path) == (True, (), "batch")
