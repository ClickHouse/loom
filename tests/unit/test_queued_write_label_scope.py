"""A write that runs in no request is judged in the label scope of whoever asked for it.

The extraction queue replays a deferred `memory.set_from_messages` (`defer`, or an agent on
the operator's `extraction_defer_agents` list) with no token bound, and the observe worker
replays a session's observations the same way. Each reads the namespace's rows to judge
its facts: the conflict check's peers and, under `newest_wins`, the rows of a same-key
write's key. A row that carries a removal entry whose rule lapsed is served only to a
reader the gate admits to the removed namespace, so neither replay may retire, flag or
name it for an asker that reader is not, nor answer that asker's row `conflicted` beside
it.

A queued request keeps the claims of the token that queued it, and its replay reads in the
label scope those claims read when it runs: the removals and the gate are read then, so a
grant revoked since applies. A request that kept none (one build N-1 queued), a token that
would be refused now, and the observe worker, which keeps no token, are judged as no
principal: they read only the rows every reader of the namespace reads. With auth off every
caller reads every row, and so does the replay.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import jwt, namespace_labels, revocation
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
    return principal(
        "writer",
        org=ORG,
        namespaces=(NS, *namespaces),
        token_id="t-1",
        issued_at=int(time.time()) - 60,
        **fields,
    )


HOLDER = _token("s")  # the gate admits it to `s`: it reads the hidden row
LACKING = _token()  # it does not


def _queued(auth: Any) -> dict[str, Any]:
    """The queue row of a deferred capture `auth` sent."""
    capture = MemorySetFromMessagesInput(
        org=ORG,
        namespace=NS,
        agent="cursor",
        messages=[{"role": "user", "content": "Deploys happen on Tuesday"}],
        defer=True,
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


@pytest.mark.parametrize(
    "case", ["queued_by_n_minus_1", "revoked", "expired", "unread_list", "unknown_claims"]
)
async def test_a_replay_whose_token_cannot_be_judged_reads_what_every_reader_reads(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when a replay whose enqueuer cannot be judged now reads a row that some reader
    of the namespace is not served: a row build N-1 queued keeps no claims, a token revoked
    or expired since would be refused, a revocation list this process has not read judges
    nothing, and claims of another set cannot be read whole. Each is judged as no
    principal, even where the token was admitted to the removed namespace."""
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
    row["payload"] = json.dumps(payload)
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

    from server.auth import deferred_reader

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
