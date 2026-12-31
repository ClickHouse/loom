"""conversation.delete: who may delete a session (`delete_verdict` over S11 and the writer
list), the saga it runs, and the `deletable` flag search hits carry by the same rule."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.auth import authz, fail_closed
from server.auth.jwt import AuthInfo
from server.auth.service_accounts import RegistryUnreadable
from server.core import label_scope, leases, request_work
from server.core.errors import AuthInsufficientError, NotFoundError, OverloadedError
from server.core.pg import PostgresUnavailableError
from server.erasure.app import handlers as erasure_handlers
from server.erasure.app import ledger_reads, saga, saga_steps
from server.knowledge.api.models_conversations import ConversationDeleteInput
from server.knowledge.app import conversations
from server.knowledge.app import session_reach as reach_app
from server.knowledge.domain.session_reach import delete_verdict
from server.knowledge.store import session_lexical
from server.settings import settings
from tests.unit.principals import acting_as

ORG, NS, SID = "acme", "team", "t-1"
ANA, BEN = "human:ana@example.com", "human:ben@example.com"
ANA_CI = "process:sa:ana-ci"
DONE = datetime(2026, 12, 1, 12, 0, 0)
REAL_ERASE_SESSION = erasure_handlers.erase_session


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A session written by `writers`, with evidence turns in the derived shadow by
    `apart`, a caller who is admin only when `admin`, Ana's one general token, no open
    saga, and a saga that completes."""
    from tests.unit.claims_fake import held_leases

    held_leases(monkeypatch)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    world: dict[str, Any] = {
        "writers": {ANA},
        "apart": set(),
        "admin": False,
        "open": [],
        "erased": [],
    }

    async def session_writers(org: str, pairs: list[tuple[str, str]], **_: Any) -> Any:
        return session_lexical.SessionWriters(
            *({pair: set(world[k]) for pair in pairs if world[k]} for k in ("writers", "apart"))
        )

    async def row_reach(org: str, namespace: str, role: Any) -> bool | None:
        return world["admin"]

    async def tokens_of(org: str, person: str, **_: Any) -> frozenset[str]:
        if world.get("registry_down"):
            raise RegistryUnreadable("down")
        return frozenset({"sa:ana-ci"}) if person == "ana@example.com" else frozenset()

    async def open_session_sagas(org: str, ns: str, sid: str, *, requester: str) -> Any:
        return world["open"]

    async def erase_session(org: str, ns: str, sid: str, *, requester: str) -> Any:
        world["erased"].append((org, ns, sid, requester))
        return erasure_handlers.ErasureRequestOutput(
            erasure_id="e-new",
            status=world.get("status", "completed"),
            steps=[
                {"step": "conversations.tombstone", "rows_affected": 4},
                {"step": "raw_evidence.delete", "rows_affected": 2},
                {"step": "verify.residue", "rows_affected": 0},
            ],
            requested_at=DONE,
            completed_at=DONE,
        )

    monkeypatch.setattr(session_lexical, "session_writers", session_writers)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(reach_app, "inheriting_tokens_of", tokens_of)
    monkeypatch.setattr(ledger_reads, "open_session_sagas", open_session_sagas)
    monkeypatch.setattr(erasure_handlers, "erase_session", erase_session)
    return world


def _signed_in(subject: str = "ana@example.com") -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=(),
        roles=(),
        is_service_account=False,
        session_id="s1",
    )


def _token(name: str, **fields: Any) -> AuthInfo:
    return AuthInfo(
        subject=f"sa:{name}", org=ORG, namespaces=(), roles=(), is_service_account=True, **fields
    )


async def _delete(auth: AuthInfo, sid: str = SID) -> Any:
    with acting_as(auth):
        return await conversations.handle_conversation_delete(
            ConversationDeleteInput(
                org=ORG, namespace=NS, agent="a", thread_id=sid, confirm_thread_id=sid
            )
        )


@pytest.mark.parametrize(
    ("writers", "mine", "admin", "verdict"),
    [
        ({ANA}, (ANA,), False, "allowed"),
        ({ANA, ANA_CI}, (ANA, ANA_CI), False, "allowed"),
        ({ANA, BEN}, (ANA,), False, "part"),
        ({ANA, ""}, (ANA, ""), False, "part"),  # '' is never anyone's row
        ({BEN}, (ANA,), False, "none"),
        ({BEN, ""}, (), True, "allowed"),
        (set(), (ANA,), True, "none"),  # a session with no rows is missing, even for an admin
    ],
)
def test_delete_verdict(
    writers: set[str], mine: tuple[str, ...], admin: bool, verdict: str
) -> None:
    assert delete_verdict(writers, mine, admin=admin) == verdict


@pytest.mark.parametrize(
    ("writers", "apart", "mine", "admin", "verdict"),
    [
        ({ANA}, {BEN}, (ANA,), False, "allowed"),  # Ben's turn there neither refuses nor shows
        ({ANA}, {ANA_CI}, (ANA, ANA_CI), False, "allowed"),
        ({BEN}, {ANA}, (ANA,), False, "part"),
        (set(), {ANA}, (ANA,), False, "allowed"),  # a session of Ana's turns there alone
        (set(), {BEN}, (ANA,), False, "none"),
        (set(), {BEN, ""}, (), True, "allowed"),
        (set(), {""}, ("",), False, "none"),  # '' is never anyone's row
    ],
)
def test_delete_verdict_counts_an_evidence_turn_apart_for_its_writer_and_an_admin(
    writers: set[str], apart: set[str], mine: tuple[str, ...], admin: bool, verdict: str
) -> None:
    """Fails when an evidence turn in the derived shadow, which carries no label, counts
    toward the verdict for a caller who did not write it and is no admin, refusing a
    session's writer or confirming the session to another reader, or when it counts for
    nobody, leaving a session of such turns alone missing for its writer and its admins."""
    assert delete_verdict(writers, mine, admin=admin, apart=apart) == verdict


async def test_writer_deletes_own_session(_world: dict[str, Any]) -> None:
    out = await _delete(_signed_in())
    assert _world["erased"] == [(ORG, NS, SID, ANA)]
    assert (out.erasure_id, out.status, out.deleted_at) == ("e-new", "completed", DONE)
    # per saga step; the residue check deletes nothing and is left out
    assert out.rows_affected == {"conversations.tombstone": 4, "raw_evidence.delete": 2}
    assert out.total == 6


@pytest.mark.parametrize("admin", [False, True], ids=["the session's writer", "an admin"])
@pytest.mark.parametrize(
    ("possible", "counted"),
    [(True, False), (False, True)],
    ids=["an org that may hold a labelled row", "an org that holds none"],
)
async def test_the_answer_counts_only_where_no_step_counts_a_row_a_label_hides(
    _world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    admin: bool,
    possible: bool,
    counted: bool,
) -> None:
    """Fails when a delete in an org that may hold a labelled row answers its steps'
    counts: the erasure deletes the turns of every label set in the namespace's derived
    shadow, and the evidence turns and chunks a capture stored there, which its caller may
    not be served, so a count would tell them how many such rows the session held. In an
    org that holds no labelled row no reader is kept from a row a step counts, and the
    counts are answered."""
    asked: list[str] = []

    async def check(org: str) -> bool:
        asked.append(org)
        return possible

    monkeypatch.setattr(label_scope, "_labels_possible", check)
    _world["admin"] = admin
    out = await _delete(_signed_in())
    assert (out.erasure_id, out.status, out.deleted_at) == ("e-new", "completed", DONE)
    counts = {"conversations.tombstone": 4, "raw_evidence.delete": 2} if counted else {}
    assert (out.rows_affected, out.total) == (counts, sum(counts.values()))
    assert asked == [ORG]


@pytest.mark.parametrize("admin", [False, True], ids=["the session's writer", "an admin"])
async def test_the_answer_never_counts_the_org_s_transfer_bundles(
    _world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, admin: bool
) -> None:
    """Fails when the answer counts what `instance_transfers.drop` dropped: the step drops
    every transfer bundle of the org, which only a platform admin reads, so its count would
    tell the session's writer or a namespace's admin how many the org held. The session's
    own steps are counted, in an org that holds no labelled row."""

    async def erase_session(org: str, ns: str, sid: str, *, requester: str) -> Any:
        return erasure_handlers.ErasureRequestOutput(
            erasure_id="e-new",
            status="completed",
            steps=[
                {"step": "conversations.tombstone", "rows_affected": 4},
                {"step": "instance_transfers.drop", "rows_affected": 3},
                {"step": "verify.residue", "rows_affected": 0},
            ],
            requested_at=DONE,
            completed_at=DONE,
        )

    # The name the saga runs the step under, so the answer cannot miss it after a rename.
    assert "instance_transfers.drop" in {name for name, _ in saga_steps.SESSION_STEPS}
    monkeypatch.setattr(erasure_handlers, "erase_session", erase_session)
    _world["admin"] = admin
    out = await _delete(_signed_in())
    assert (out.rows_affected, out.total) == ({"conversations.tombstone": 4}, 4)


async def test_admin_deletes_any_session(_world: dict[str, Any]) -> None:
    _world.update(writers={BEN, ""}, admin=True)
    await _delete(_signed_in())
    assert len(_world["erased"]) == 1


async def test_personal_token_session_is_the_persons(_world: dict[str, Any]) -> None:
    # A personal token writes as its person, so the person deletes what it wrote.
    await _delete(_token("ana-pt", creator="ana@example.com", reads_as_creator=True))
    assert _world["erased"][0][3] == ANA


async def test_person_deletes_session_of_own_general_token(_world: dict[str, Any]) -> None:
    _world["writers"] = {ANA_CI}
    await _delete(_signed_in())
    assert len(_world["erased"]) == 1


async def test_registry_unreadable_answers_404(_world: dict[str, Any]) -> None:
    _world.update(writers={ANA_CI}, registry_down=True)
    with pytest.raises(NotFoundError):
        await _delete(_signed_in())
    assert _world["erased"] == []


async def test_other_writer_404(_world: dict[str, Any]) -> None:
    _world["writers"] = {BEN}
    with pytest.raises(NotFoundError, match=f"no session {SID} of yours in {NS}"):
        await _delete(_signed_in())
    assert _world["erased"] == []


async def test_a_token_never_deletes_its_creators_session(_world: dict[str, Any]) -> None:
    # An admin's shared token is its own writer, not the admin.
    with pytest.raises(NotFoundError):
        await _delete(_token("ana-ci", creator="ana@example.com"), sid=SID)


@pytest.mark.parametrize("other", [BEN, ""])
async def test_part_written_session_403(_world: dict[str, Any], other: str) -> None:
    _world["writers"] = {ANA, other}
    with pytest.raises(AuthInsufficientError) as refused:
        await _delete(_signed_in())
    message = str(refused.value)
    assert f"an admin of '{NS}' can delete it" in message
    assert "ben" not in message  # never names another writer
    assert _world["erased"] == []


async def test_missing_session_404(_world: dict[str, Any]) -> None:
    _world.update(writers=set(), admin=True)
    with pytest.raises(NotFoundError):
        await _delete(_signed_in())


@pytest.mark.parametrize(
    ("subject", "admin"), [("ana@example.com", False), ("ben@example.com", True)]
)
async def test_a_session_of_evidence_turns_stored_apart_alone_is_deleted_by_its_writer(
    _world: dict[str, Any], subject: str, admin: bool
) -> None:
    """Fails when a session whose only rows are the evidence turns a capture of Ana's stored
    in the derived shadow is missing for Ana or for an admin, or found by anyone else."""
    _world.update(writers=set(), apart={ANA}, admin=admin)
    await _delete(_signed_in(subject))
    assert len(_world["erased"]) == 1
    _world["admin"] = False
    with pytest.raises(NotFoundError):
        await _delete(_signed_in("ben@example.com"))
    assert len(_world["erased"]) == 1


@pytest.mark.parametrize(
    ("writers", "admin", "refusal", "marked"),
    [
        ({BEN}, None, NotFoundError, True),
        ({ANA, BEN}, None, AuthInsufficientError, True),
        ({BEN}, False, NotFoundError, False),  # a verified refusal is the caller's
        ({ANA}, None, None, False),  # the writer rule admits: the unread check decided nothing
    ],
)
async def test_an_unread_admin_check_marks_only_the_delete_it_refuses(
    _world: dict[str, Any],
    writers: set[str],
    admin: bool | None,
    refusal: type[Exception] | None,
    marked: bool,
) -> None:
    """Fails when a delete refused while the admin check could not be read counts as the
    caller's error, or when one the writer rule allows counts as the server's."""
    _world.update(writers=writers, admin=admin)
    request_work.begin()
    if refusal is None:
        await _delete(_signed_in())
    else:
        with pytest.raises(refusal):
            await _delete(_signed_in())
    assert fail_closed.answered_unverified() is marked
    assert len(_world["erased"]) == (refusal is None)


@pytest.mark.parametrize(("state", "status"), [("queued", "in_progress"), ("failed", "failed")])
async def test_repeat_delete_reuses_saga(_world: dict[str, Any], state: str, status: str) -> None:
    _world["open"] = [
        {"erasure_id": "e-1", "requester": ANA, "state": state, "namespace": NS, "session_id": SID}
    ]
    out = await _delete(_signed_in())
    assert (out.erasure_id, out.status, out.deleted_at) == ("e-1", status, None)
    assert _world["erased"] == []


@pytest.mark.parametrize(("requester", "session"), [(ANA, SID), (BEN, SID), (ANA, "other")])
async def test_an_open_delete_whose_turns_are_gone_is_told_to_its_requester_alone(
    _world: dict[str, Any], requester: str, session: str
) -> None:
    """Fails when a second delete answers 404 while the caller's erasure of the session is
    unfinished, or when anyone else learns from it that the session exists."""
    _world["writers"] = set()
    _world["open"] = [
        {
            "erasure_id": "e-1",
            "requester": requester,
            "state": "in_progress",
            "namespace": NS,
            "session_id": session,
        }
    ]
    if (requester, session) == (ANA, SID):
        out = await _delete(_signed_in())
        assert (out.erasure_id, out.status) == ("e-1", "in_progress")
    else:
        with pytest.raises(NotFoundError):
            await _delete(_signed_in())
    assert _world["erased"] == []


async def test_requester_saga_cap(_world: dict[str, Any]) -> None:
    def saga(i: int, requester: str = ANA) -> dict[str, Any]:
        return {
            "erasure_id": f"e-{i}",
            "requester": requester,
            "state": "in_progress",
            "namespace": NS,
            "session_id": f"other-{i}",
        }

    _world["open"] = [saga(1), saga(2), saga(3, requester=BEN)]
    await _delete(_signed_in())  # two of Ana's own: a third may start
    _world["open"] = [saga(1), saga(2), saga(3)]
    with pytest.raises(OverloadedError) as busy:
        await _delete(_signed_in())
    assert busy.value.extra["retry_after_s"] == 60
    assert len(_world["erased"]) == 1


async def test_failed_saga_has_no_deleted_at(_world: dict[str, Any]) -> None:
    _world["status"] = "failed"
    out = await _delete(_signed_in())
    assert (out.status, out.deleted_at) == ("failed", None)


async def test_a_run_that_cannot_write_its_row_answers_the_erasure_in_progress(
    _world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a delete whose erasure is recorded answers the store's error, or says the
    session is gone."""

    async def begin(input: Any, **_: Any) -> Any:
        return input, {}, "e-new", DONE

    async def steps(*_: Any) -> Any:
        raise PostgresUnavailableError("Postgres did not answer")

    async def every_replica() -> None:
        return None

    @asynccontextmanager
    async def session() -> Any:
        yield

    monkeypatch.setattr(erasure_handlers, "erase_session", REAL_ERASE_SESSION)
    monkeypatch.setattr(erasure_handlers, "require_session_rollout", every_replica)
    monkeypatch.setattr(erasure_handlers, "saga_session", session)
    monkeypatch.setattr(erasure_handlers, "begin_erasure", begin)
    monkeypatch.setattr(saga, "_run_steps", steps)
    out = await _delete(_signed_in())
    assert (out.erasure_id, out.status, out.deleted_at) == ("e-new", "in_progress", None)
    assert (out.rows_affected, out.total) == ({}, 0)


async def test_a_lease_lost_during_the_erasure_answers_retry_and_a_second_delete_its_id(
    _world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the open erasure is started again, or the documented way to its id is gone."""

    async def erase(org: str, ns: str, sid: str, *, requester: str) -> Any:
        _world["open"] = [
            {
                "erasure_id": "e-1",
                "requester": requester,
                "state": "in_progress",
                "namespace": ns,
                "session_id": sid,
            }
        ]
        raise leases.LeaseLost("conversation-saved")

    monkeypatch.setattr(erasure_handlers, "erase_session", erase)
    with pytest.raises(OverloadedError) as lost:
        await _delete(_signed_in())
    assert "erasure_id" not in lost.value.to_detail()
    out = await _delete(_signed_in())
    assert (out.erasure_id, out.status) == ("e-1", "in_progress")


async def test_rollout_gate_refuses_before_any_write(
    _world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def not_yet(*_: Any) -> bool:
        return False

    monkeypatch.setattr(erasure_handlers, "erase_session", REAL_ERASE_SESSION)
    monkeypatch.setattr(erasure_handlers.machines, "fleet_at", not_yet)
    with pytest.raises(OverloadedError) as busy:
        await _delete(_signed_in())
    assert busy.value.extra["retry_after_s"] == 30


def test_confirm_and_session_guards() -> None:
    def make(**kw: Any) -> ConversationDeleteInput:
        return ConversationDeleteInput(org=ORG, namespace=NS, agent="a", **kw)

    assert make(ref="session:t-1#3", confirm_thread_id="t-1").session_id == "t-1"
    assert make(thread_id="t-1", confirm_thread_id="t-1").session_id == "t-1"
    for bad in (
        {"thread_id": "-", "confirm_thread_id": "-"},  # the sentinel names no session
        {"ref": "session:-#1", "confirm_thread_id": "-"},
        {"confirm_thread_id": "t-1"},
        {"thread_id": "t-1", "ref": "session:t-1#3", "confirm_thread_id": "t-1"},
        {"ref": "thread t-1 turn 3", "confirm_thread_id": "t-1"},
    ):
        with pytest.raises(ValidationError):
            make(**bad)
    # each refused ref says why: the sentinel names no session, any other shape is no ref
    with pytest.raises(ValidationError, match='"-" means no session'):
        make(ref="session:-#1", confirm_thread_id="-")
    with pytest.raises(ValidationError, match="ref must look like session:<id>#<turn>"):
        make(ref="thread t-1 turn 3", confirm_thread_id="t-1")


async def test_deletable_reads_whole_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session is deletable only when every writer S11 read is the caller's: a page that
    shows only Ana's turns does not make a session with Ben's or unrecorded rows hers. A
    session of evidence turns in the derived shadow alone is deletable by their writer and
    by an admin."""
    seen: dict[tuple[str, str], set[str]] = {
        (NS, "mine"): {ANA, ANA_CI},
        (NS, "mixed"): {ANA, ""},
        ("other", "bens"): {BEN},
    }
    apart = {(NS, "apart"): {ANA}, (NS, "bens-apart"): {BEN}, ("other", "apart"): {BEN}}
    reads: list[list[tuple[str, str]]] = []

    async def session_writers(org: str, pairs: list[tuple[str, str]], **_: Any) -> Any:
        reads.append(pairs)
        return session_lexical.SessionWriters(
            {p: seen[p] for p in pairs if p in seen}, {p: apart[p] for p in pairs if p in apart}
        )

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        return namespace == "other"

    monkeypatch.setattr(session_lexical, "session_writers", session_writers)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    sessions = {(NS, "mine"), (NS, "mixed"), ("other", "bens"), (NS, "gone"), *apart}
    got = await conversations.deletable_sessions(ORG, sessions, (ANA, ANA_CI))
    assert got == {(NS, "mine"), ("other", "bens"), (NS, "apart"), ("other", "apart")}
    assert len(reads) == 1  # one statement for the whole page
    assert await conversations.deletable_sessions(ORG, set(), (ANA,)) == set()
    assert len(reads) == 1


async def test_an_unread_admin_check_leaves_deletable_to_the_writer_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a session reads deletable on an admin check that could not be read, or
    when that check, which withholds no turn, counts the request as the server's."""

    async def session_writers(org: str, pairs: list[tuple[str, str]], **_: Any) -> Any:
        return session_lexical.SessionWriters({(NS, "mine"): {ANA}, (NS, "bens"): {BEN}}, {})

    async def row_reach(org: str, namespace: str, role: Any) -> None:
        return None

    monkeypatch.setattr(session_lexical, "session_writers", session_writers)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    request_work.begin()
    got = await conversations.deletable_sessions(ORG, {(NS, "mine"), (NS, "bens")}, (ANA,))
    assert got == {(NS, "mine")}
    assert fail_closed.answered_unverified() is False


async def test_search_hits_say_deletable(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.api.models_conversations import ConversationSearchInput
    from server.knowledge.app import session_search
    from server.knowledge.domain.session_refs import SessionHit

    def hit(session_id: str) -> SessionHit:
        return SessionHit(
            namespace=NS,
            session_id=session_id,
            msg_id="m1",
            content_hash=1,
            said="user",
            ts=DONE,
            writer=ANA,
            source="conversation",
            match="lexical",
            turn=1,
        )

    async def search(q: Any) -> Any:
        return session_search.SessionPage(hits=[hit("mine"), hit("mixed")], mine=(ANA,))

    reads: list[Any] = []

    async def session_writers(org: str, pairs: list[tuple[str, str]], **_: Any) -> Any:
        reads.append(pairs)
        return session_lexical.SessionWriters({(NS, "mine"): {ANA}, (NS, "mixed"): {ANA, BEN}}, {})

    async def namespaces_to_search(org: str, namespace: str, scope: Any) -> Any:
        return [namespace], []

    monkeypatch.setattr(conversations, "namespaces_to_search", namespaces_to_search)
    monkeypatch.setattr(session_search, "search", search)
    monkeypatch.setattr(session_lexical, "session_writers", session_writers)
    query = ConversationSearchInput(org=ORG, namespace=NS, agent="a", query="deploy")
    with acting_as(_signed_in()):
        out = await conversations.handle_conversation_search(query)
        assert [(h.thread_id, h.deletable) for h in out.hits] == [("mine", True), ("mixed", False)]
        # loom_search's leg shows no delete and reads no writers
        quiet = await conversations.handle_conversation_search(query, deletable=False)
    assert [h.deletable for h in quiet.hits] == [False, False]
    assert len(reads) == 1
