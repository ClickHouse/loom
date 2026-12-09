"""Pause, resume and refresh of a worker source, against a real ClickHouse and a running
server: who may pause each kind, what each answer says of the stored copies, the refusal
a paused source gives a refresh, and what list and inspect show to which caller.

A source worker's registration is written with the registry's own writer
(`insert_worker_registration`); a source assigned to a worker subject through its op."""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest

from tests.integration._resources import unique_org
from tests.integration._sources import NAME as NATIVE
from tests.integration._sources import seed_source

TEAM = "team"
OWNER = "olga"
WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "host-control"
DIGEST = "ab" * 32
RESOURCES = ("doc:one", "doc:two", "doc:three")


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


def _code(answer: httpx.Response) -> tuple[int, str]:
    detail = answer.json().get("detail")
    return answer.status_code, str(detail.get("code")) if isinstance(detail, dict) else ""


def _registration(org: str, name: str = "handbook", **fields: Any) -> Any:
    """A source worker's registration row of `org`'s namespace `team`, owned by `olga`."""
    from server.knowledge.domain.mcp_identity import ResourceIdentity
    from server.knowledge.domain.mcp_worker_source import (
        WorkerSourceConfig,
        encode_worker_source,
    )

    values: dict[str, Any] = {
        "version": 1,
        "worker_id": UUID(int=3),
        "profile_digest": "b" * 64,
        "approval_generation": 7,
        "owner_connection_id": UUID(int=4),
        "owner_connection_generation": 9,
        "selection_generation": 1,
        "mode": "snapshot",
        "reader_policy": "owner_only",
    }
    return encode_worker_source(
        org=org,
        namespace=TEAM,
        name=name,
        source_id=uuid.uuid4(),
        owner=OWNER,
        config=WorkerSourceConfig(**(values | fields)),
        selection=tuple(ResourceIdentity(type="resource", id=i) for i in RESOURCES),
    )


def _store(row: Any) -> None:
    """Write `row` through the one writer of an active worker registration."""

    async def write() -> None:
        from server.core.ch import get_client
        from server.knowledge.store import sources

        ch = get_client()
        await ch.connect()
        try:
            await sources.insert_worker_registration(row)
        finally:
            await ch.disconnect()

    asyncio.run(write())


def _version(ch_client: Any, org: str, namespace: str, name: str) -> int:
    """The version of the source's registry row, which every write of it raises. A count
    of the stored rows would not do: a merge folds older versions away."""
    rows = ch_client.query(
        "SELECT version FROM loom.knowledge_sources FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}",
        parameters={"org": org, "ns": namespace, "name": name},
    ).result_rows
    return int(rows[0][0])


def _requested(ch_client: Any, org: str, namespace: str, name: str) -> str:
    """The stamp of the sync request that waits in the source's state, '' when none does."""
    rows = ch_client.query(
        "SELECT JSONExtractString(detail, 'requested_at') FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        parameters={"org": org, "ns": namespace, "key": f"knowledge_source:{name}"},
    ).result_rows
    return str(rows[0][0]) if rows else ""


def _assigned(
    base: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str, str]:
    """A fresh org whose agent `scout` has its home and the source `notes` assigned to
    it: the org, the token of the subject that assigned it and the worker subject's."""
    return _assigned_in(base, mint_test_token, ch_client, worker_source_org(unique_org(label)))


def _assigned_in(base: str, mint_test_token: Any, ch_client: Any, org: str) -> tuple[str, str, str]:
    """`_assigned`, in the org given."""
    ch_client.insert(
        "loom.namespaces",
        [[org, HOME, WORKER, ["machine:fleet"]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    made = _post(
        base,
        host,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": HOME,
            "name": "notes",
            "worker_subject": WORKER,
            "reader": "pages",
            "ref": "notes-1",
            "generation": 3,
            "profile_digest": DIGEST,
            "selection": "selected",
            "items": [{"id": "page-1"}, {"id": "page-2"}],
        },
    )
    assert made.status_code == 200, made.text[:300]
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    return org, host, worker


def _upload_one(base: str, worker: str, org: str) -> None:
    """The worker subject claims its source's turn, uploads one copy and ends the turn."""
    at = {"org": org, "namespace": HOME, "name": "notes"}
    poll = {"org": org, "readers": ["pages"], "profile_digests": [DIGEST]}
    turn = _post(base, worker, "knowledge.source.worker.claim", poll)
    assert turn.status_code == 200 and turn.json()["status"] == "claimed", turn.text[:300]
    text = "# Rota\n\nThe lamp is trimmed at dusk by the second keeper."
    put = _post(
        base,
        worker,
        "knowledge.source.worker.put",
        {
            **at,
            "claim": turn.json()["claim"],
            "document_id": "page-1",
            "revision": "r1",
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "title": "Page page-1",
            "mime_type": "text/markdown",
            "payload": text,
        },
    )
    assert put.status_code == 200 and put.json()["status"] == "stored", put.text[:300]
    done = _post(
        base,
        worker,
        "knowledge.source.worker.commit",
        {**at, "claim": turn.json()["claim"], "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200, done.text[:300]


def _entry(base: str, token: str, org: str, namespace: str, name: str) -> dict[str, Any]:
    listed = _post(base, token, "knowledge.source.list", {"org": org, "namespace": namespace})
    assert listed.status_code == 200, listed.text[:300]
    (entry,) = [s for s in listed.json()["sources"] if s["name"] == name]
    return dict(entry)


def test_a_pause_sent_twice_writes_one_version(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a pause the source already holds writes a second row version, for a
    source worker's registration or an assigned source, or when the second call answers
    something else than the first."""
    base = control_plane_url
    org, host, _worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-twice")
    _store(_registration(org))
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    for token, namespace, name in ((admin, TEAM, "handbook"), (host, HOME, "notes")):
        at = {"org": org, "namespace": namespace, "name": name}
        before = _version(ch_client, org, namespace, name)
        first = _post(base, token, "knowledge.source.update", {**at, "paused": True})
        assert first.status_code == 200, first.text[:300]
        paused = _version(ch_client, org, namespace, name)
        assert paused > before
        again = _post(base, token, "knowledge.source.update", {**at, "paused": True})
        assert again.status_code == 200 and again.json() == first.json(), again.text[:300]
        assert _version(ch_client, org, namespace, name) == paused
        assert _entry(base, token, org, namespace, name)["paused"] is True
        resumed = _post(base, token, "knowledge.source.update", {**at, "paused": False})
        assert resumed.status_code == 200 and resumed.json()["copies"] == "kept"
        assert _version(ch_client, org, namespace, name) > paused
        assert _entry(base, token, org, namespace, name)["paused"] is False
        unchanged = _post(base, token, "knowledge.source.update", {**at, "paused": False})
        assert unchanged.status_code == 200 and unchanged.json() == resumed.json()
    # A registration's pause keeps its copies; a paused assigned source without one holds none.
    assert first.json()["copies"] == "none"


RESUME = "resume it with knowledge.source.update (paused: false), then ask again"


def test_a_refresh_of_a_paused_source_is_refused_by_name_for_both_kinds(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a paused source's refresh answers as a source that does not exist, when
    the refusal does not name the resume, or when it records a request all the same."""
    base = control_plane_url
    org, host, _worker = _assigned(
        base, mint_test_token, ch_client, worker_source_org, "wsc-refuse"
    )
    _store(_registration(org))
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    for pauses, asks, namespace, name in (
        (admin, admin, TEAM, "handbook"),
        (host, writer, HOME, "notes"),
    ):
        at = {"org": org, "namespace": namespace, "name": name}
        paused = _post(base, pauses, "knowledge.source.update", {**at, "paused": True})
        assert paused.status_code == 200, paused.text[:300]
        refused = _post(base, asks, "knowledge.source.sync_now", at)
        assert _code(refused) == (409, "SOURCE_PAUSED"), refused.text[:300]
        assert refused.json()["detail"]["message"] == f"source {name!r} is paused; {RESUME}"
        assert _requested(ch_client, org, namespace, name) == ""
        # Resumed, the same call records one request, and a second call leaves it as it is.
        resumed = _post(base, pauses, "knowledge.source.update", {**at, "paused": False})
        assert resumed.status_code == 200, resumed.text[:300]
        asked = _post(base, asks, "knowledge.source.sync_now", {**at, "full": True})
        assert asked.status_code == 200 and asked.json()["copies"] == "kept", asked.text[:300]
        assert asked.json()["starts_after"] == ""
        stamp = _requested(ch_client, org, namespace, name)
        assert stamp
        again = _post(base, asks, "knowledge.source.sync_now", at)
        assert again.status_code == 200 and again.json() == asked.json()
        assert _requested(ch_client, org, namespace, name) == stamp
    # A registration has no listing: `full` is not recorded for it.
    full = ch_client.query(
        "SELECT JSONExtractBool(detail, 'full') FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        parameters={"org": org, "ns": TEAM, "key": "knowledge_source:handbook"},
    ).result_rows
    assert full == [(False,)]


def _sign_in_on(base: str) -> bool:
    """Whether the server under test checks bearers: a read route answers 401 without one."""
    return httpx.get(f"{base}/v1/me/service_accounts", timeout=10).status_code == 401


def test_only_the_owner_or_an_admin_pauses_a_registered_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a writer of the namespace who neither owns the registration nor
    administers the namespace pauses, resumes or refreshes it, or when a refused call
    writes a row version or a request. The refusal is the one the registration's removal
    gives: a person who is not the owner is answered as an owner whose account is
    unavailable, and a caller the server cannot verify as a person (a service account,
    or anyone with sign-in off) as one without a personal identity."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-operator"))
    _store(_registration(org))
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    before = _version(ch_client, org, TEAM, "handbook")
    # A person's sign-in session, which is what the server verifies as a person.
    person = mint_test_token(
        org=org,
        namespaces=[TEAM],
        roles=["writer"],
        subject="wes",
        is_service_account=False,
        session_id=f"session-{uuid.uuid4().hex[:8]}",
        first_party=True,
    )
    service = mint_test_token(org=org, namespaces=[TEAM], roles=["writer"], subject="sa:job")
    # With sign-in off the server verifies no caller as a person, so the person is
    # answered as the service account is.
    not_owner = (422, "CONNECTION_UNAVAILABLE") if _sign_in_on(base) else (403, "AUTH_INSUFFICIENT")
    for op, body in (
        ("knowledge.source.update", {**at, "paused": True}),
        ("knowledge.source.update", {**at, "paused": False}),
        ("knowledge.source.sync_now", at),
    ):
        refused = _post(base, person, op, body)
        assert _code(refused) == not_owner, (op, refused.text[:300])
        refused = _post(base, service, op, body)
        assert _code(refused) == (403, "AUTH_INSUFFICIENT"), (op, refused.text[:300])
    assert _version(ch_client, org, TEAM, "handbook") == before
    assert _requested(ch_client, org, TEAM, "handbook") == ""
    # Positive control: the namespace's administrator pauses it.
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    paused = _post(base, admin, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200 and paused.json()["copies"] == "kept", paused.text[:300]
    assert _version(ch_client, org, TEAM, "handbook") > before


def test_only_the_registrant_pauses_an_assigned_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when anyone but the subject that assigned the source pauses or resumes it:
    another administrator of the namespace, its worker subject or a platform admin."""
    base = control_plane_url
    org, host, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-owner")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    before = _version(ch_client, org, HOME, "notes")
    other = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="ada")
    platform = mint_test_token(
        org=org, namespaces=["*"], roles=["admin", "platform_admin"], subject="operator"
    )
    for token in (other, worker, platform):
        for flag in (True, False):
            refused = _post(base, token, "knowledge.source.update", {**at, "paused": flag})
            assert _code(refused) == (403, "SOURCE_MANAGED_BY_REGISTRANT"), refused.text[:300]
    assert _version(ch_client, org, HOME, "notes") == before
    paused = _post(base, host, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200, paused.text[:300]
    assert _version(ch_client, org, HOME, "notes") > before


def test_a_pause_of_an_assigned_source_names_when_its_copies_are_withheld_and_deleted(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a pause of a source that holds a copy does not say `expiring` with the
    two times its list entry shows, when the second pause answers otherwise, or when a
    source without a copy answers times for copies it does not hold."""
    base = control_plane_url
    org, host, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-expire")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    empty = _post(base, host, "knowledge.source.update", {**at, "paused": True})
    assert empty.status_code == 200, empty.text[:300]
    assert (empty.json()["copies"], empty.json()["copies_withheld_at"]) == ("none", "")
    assert empty.json()["copies_delete_at"] == ""
    resumed = _post(base, host, "knowledge.source.update", {**at, "paused": False})
    assert resumed.status_code == 200 and resumed.json()["copies"] == "kept", resumed.text[:300]
    assert resumed.json()["copies_withheld_at"] == resumed.json()["copies_delete_at"] == ""

    _upload_one(base, worker, org)
    paused = _post(base, host, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200 and paused.json()["copies"] == "expiring", paused.text[:300]
    sync = _entry(base, host, org, HOME, "notes")["sync"]
    assert sync["copies_withheld_at"] and sync["copies_delete_at"]
    shown = (paused.json()["copies_withheld_at"], paused.json()["copies_delete_at"])
    assert shown == (sync["copies_withheld_at"], sync["copies_delete_at"])
    again = _post(base, host, "knowledge.source.update", {**at, "paused": True})
    assert again.status_code == 200 and again.json() == paused.json()
    # The paused source is not claimed by its worker subject.
    poll = {"org": org, "readers": ["pages"], "profile_digests": [DIGEST]}
    claim = _post(base, worker, "knowledge.source.worker.claim", poll)
    assert claim.status_code == 200 and claim.json()["status"] == "none", claim.text[:300]


def test_remove_says_what_happens_to_the_copies(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a removal's `copies` says `retiring` for a source that stores nothing,
    `none` for one whose copies are being removed, or any word for a native source."""
    base = control_plane_url
    org, host, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-remove")
    admin = mint_test_token(org=org, namespaces=[TEAM, HOME], roles=["admin"], subject="ada")

    def remove(token: str, namespace: str, name: str) -> dict[str, Any]:
        body = {"org": org, "namespace": namespace, "name": name, "confirm": name}
        removed = _post(base, token, "knowledge.source.remove", body)
        assert removed.status_code == 200, removed.text[:300]
        return dict(removed.json())

    # An assigned source that holds a copy, then the same assignment made again without one.
    _upload_one(base, worker, org)
    assert remove(host, HOME, "notes")["copies"] == "retiring"
    # A registration in a namespace without a mirror, and a `live` one, store nothing.
    _store(_registration(org))
    _store(_registration(org, name="lookup", mode="live"))
    assert remove(admin, TEAM, "handbook")["copies"] == "none"
    assert remove(admin, TEAM, "lookup")["copies"] == "none"
    # A native source is not a worker source: no word.
    seed_source(ch_client, org, TEAM)
    assert remove(admin, TEAM, NATIVE)["copies"] == ""
    other = worker_source_org(unique_org("wsc-remove-empty"))
    _org, other_host, _other_worker = _assigned_in(base, mint_test_token, ch_client, other)
    body = {"org": other, "namespace": HOME, "name": "notes", "confirm": "notes"}
    removed = _post(base, other_host, "knowledge.source.remove", body)
    assert removed.status_code == 200 and removed.json()["copies"] == "none", removed.text[:300]


def test_the_list_shows_the_pause_to_every_reader_and_the_state_to_an_admin(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a reader of the namespace is not shown that a worker source is paused,
    when a reader is shown the registration's turn state, or when an administrator of
    the namespace cannot tell a state that was never recorded from one withheld."""
    base = control_plane_url
    org, host, _worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-list")
    _store(_registration(org))
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    reader = mint_test_token(org=org, namespaces=[TEAM, HOME], roles=["viewer"], subject="rita")
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    for token in (reader, admin):
        assert _entry(base, token, org, TEAM, "handbook")["paused"] is False
    asked = _post(base, admin, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    paused = _post(base, admin, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200, paused.text[:300]
    held = _post(
        base,
        host,
        "knowledge.source.update",
        {"org": org, "namespace": HOME, "name": "notes", "paused": True},
    )
    assert held.status_code == 200, held.text[:300]

    seen = _entry(base, reader, org, TEAM, "handbook")
    assert seen["paused"] is True and seen["owned_by_caller"] is False
    worker = seen["worker"]
    assert (worker["status"], worker["last_synced_at"], worker["requested_at"]) == (None,) * 3
    assert worker["worker_id"] is None and worker["resources"] is None
    assert _entry(base, reader, org, HOME, "notes")["paused"] is True
    # The administrator: nothing recorded of a turn yet (''), and the request that waits.
    shown = _entry(base, admin, org, TEAM, "handbook")["worker"]
    assert (shown["status"], shown["last_synced_at"]) == ("", "")
    assert shown["requested_at"] == _requested(ch_client, org, TEAM, "handbook") != ""
    # The selected ids are the owner's alone, and never on the list.
    assert shown["resources"] is None and shown["connection_id"] is None
    # A native source is never paused.
    seed_source(ch_client, org, TEAM)
    assert _entry(base, admin, org, TEAM, NATIVE)["paused"] is False


def test_inspect_answers_no_selected_id_to_an_admin_or_a_reader(
    control_plane_url: str, mint_test_token: Any, worker_source_org: Any
) -> None:
    """Fails when inspect answers a registration's selected resource ids to a caller who
    is not its owner: an administrator of the namespace is shown the worker and its
    turn's state, never the ids."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-inspect"))
    _store(_registration(org))
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    reader = mint_test_token(org=org, namespaces=[TEAM], roles=["viewer"], subject="rita")
    for token in (admin, reader):
        answer = _post(base, token, "knowledge.source.inspect", at)
        assert answer.status_code == 200, answer.text[:300]
        assert not any(resource in answer.text for resource in RESOURCES)
        worker = answer.json()["worker"]
        assert worker["resources"] is None and worker["resource_count"] == len(RESOURCES)
        assert answer.json()["assignment"] is None and answer.json()["paused"] is False
    assert _post(base, admin, "knowledge.source.inspect", at).json()["worker"]["status"] == ""
    assert _post(base, reader, "knowledge.source.inspect", at).json()["worker"]["status"] is None


def test_inspect_answers_the_assignments_fields_to_the_registrant_alone(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the connection, generation or profile of an assignment is answered to
    anyone but the subject that assigned it, or when that subject cannot read back what
    it wrote."""
    base = control_plane_url
    org, host, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "wsc-block")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    own = _post(base, host, "knowledge.source.inspect", at)
    assert own.status_code == 200, own.text[:300]
    assert own.json()["assignment"] == {
        "ref": "notes-1",
        "generation": 3,
        "profile_digest": DIGEST,
        "selection": "selected",
        "changed_since": False,
    }
    other = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="ada")
    reader = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="rita")
    for token in (other, reader, worker):
        answer = _post(base, token, "knowledge.source.inspect", at)
        assert answer.status_code == 200 and answer.json()["assignment"] is None
        assert DIGEST not in answer.text and "notes-1" not in answer.text
    # The list is read by every member and carries no block.
    assert "assignment" not in _entry(base, host, org, HOME, "notes")


def test_a_caller_of_another_namespace_reads_a_missing_source(
    control_plane_url: str, mint_test_token: Any, worker_source_org: Any
) -> None:
    """Fails when a caller without the operation's role on the source's namespace gets
    another answer than a namespace that does not exist gives: the status or the code
    would tell that the source is there."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-elsewhere"))
    _store(_registration(org))
    outsider = mint_test_token(org=org, namespaces=["elsewhere"], roles=["admin"], subject="eve")
    named = {"org": org, "name": "handbook"}
    for op, body in (
        ("knowledge.source.update", {**named, "paused": True}),
        ("knowledge.source.sync_now", named),
        ("knowledge.source.inspect", named),
    ):
        closed = _post(base, outsider, op, {**body, "namespace": TEAM})
        absent = _post(base, outsider, op, {**body, "namespace": f"missing-{uuid.uuid4().hex[:6]}"})
        assert closed.status_code == absent.status_code != 200, (op, closed.text, absent.text)
        assert _code(closed) == _code(absent), op
        assert "handbook" not in closed.text and "paused" not in closed.text


def test_a_live_or_native_source_refuses_what_does_not_apply(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a `live` registration takes a refresh request though it stores nothing,
    when a native source takes a pause, or when a pause carries an item change into a
    worker source."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-refusals"))
    _store(_registration(org, name="lookup", mode="live"))
    seed_source(ch_client, org, TEAM)
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    at = {"org": org, "namespace": TEAM}
    live = _post(base, admin, "knowledge.source.sync_now", {**at, "name": "lookup"})
    assert _code(live) == (422, "BAD_CONFIG"), live.text[:300]
    assert live.json()["detail"]["message"] == "a live source stores nothing to refresh"
    assert _requested(ch_client, org, TEAM, "lookup") == ""
    native = _post(base, admin, "knowledge.source.update", {**at, "name": NATIVE, "paused": True})
    assert _code(native) == (422, "BAD_CONFIG"), native.text[:300]
    assert native.json()["detail"]["message"] == "paused: only a worker source is paused"
    before = _version(ch_client, org, TEAM, "lookup")
    for change in (
        {"add_items": [{"type": "file", "id": "f1"}]},
        {"remove_links": ["https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOp"]},
        {"include": ["pdf"]},
        {"mine_decisions": False},
        {"mine_decisions": True},
    ):
        mixed = _post(
            base,
            admin,
            "knowledge.source.update",
            {**at, "name": "lookup", "paused": True, **change},
        )
        assert _code(mixed) == (422, "SOURCE_WORKER_OWNED"), (change, mixed.text[:300])
    assert _version(ch_client, org, TEAM, "lookup") == before
    # A `live` registration stores nothing, so its pause says `none`.
    paused = _post(base, admin, "knowledge.source.update", {**at, "name": "lookup", "paused": True})
    assert paused.status_code == 200 and paused.json()["copies"] == "none", paused.text[:300]


# The sync pass in this process, on the stores the server under test uses. The worker
# channel is a recording stand-in, and so are the reads a turn makes of the owner's
# directory standing, the collection's approval and the owner's worker account, which a
# deployment keeps under its sign-in and its Postgres authority; the registry, the sync
# states, the leases, the mirror and the documents are the real ones.


class _Channel:
    """A worker channel that records each request and answers each resource's text."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        # Set by a test that holds a read: the request waits for `release`.
        self.entered: asyncio.Event | None = None
        self.release: asyncio.Event | None = None
        # Whether the turn's last read of the registration found it paused or gone, and
        # the requests that started after such a read.
        self.read_paused = False
        self.after_pause: list[tuple[str, str]] = []
        # Set at every request's start, for a test that waits for one.
        self.asked: asyncio.Event | None = None

    async def _answer(self, op: str, scope: Any, require_current: Any) -> str:
        self.calls.append((op, scope.resource_id))
        if self.read_paused:
            self.after_pause.append((op, scope.resource_id))
        if self.asked is not None:
            self.asked.set()
        if self.entered is not None and self.release is not None:
            self.entered.set()
            await self.release.wait()
        await require_current()
        return f"text of {scope.resource_id}"

    async def copy(self, scope: Any, *, require_current: Any) -> Any:
        from server.knowledge.app.mcp_worker_read import WorkerDocument, WorkerReading

        text = await self._answer("copy", scope, require_current)
        document = WorkerDocument(
            resource_id=scope.resource_id,
            title=f"title {scope.resource_id}",
            text=text,
            revision="r1",
            source_link=None,
            mime_type="text/plain",
        )
        return WorkerReading(
            status="ok",
            request_id=uuid.uuid4(),
            fetched_at=int(time.time()),
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
            document=document,
        )

    async def check_access(self, scope: Any, *, require_current: Any) -> Any:
        from server.knowledge.app.mcp_worker_read import WorkerAccess

        text = await self._answer("check", scope, require_current)
        return WorkerAccess(
            status="ok",
            request_id=uuid.uuid4(),
            fetched_at=int(time.time()),
            content_sha256=hashlib.sha256(text.encode()).hexdigest(),
            document=None,
        )

    def reads(self) -> list[str]:
        return sorted(resource for op, resource in self.calls if op == "copy")


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> _Channel:
    """The stand-ins installed where the turn reads them, and the settings of a deployment
    that keeps worker copies."""
    from server.knowledge.app import connected_accounts, source_sync_worker
    from server.knowledge.app.mcp_worker_authority import CurrentConnection
    from server.knowledge.app.mcp_worker_protected import LiveSourceDirectory
    from server.knowledge.domain.mcp_worker_source import ReaderConnection, worker_copied
    from server.knowledge.store import sources
    from server.settings import settings

    worker = _Channel()

    async def source(org: str, namespace: str, name: str) -> Any:
        found = await sources.get_source(org, namespace, name)
        worker.read_paused = found is None or not worker_copied(found)
        return found

    async def connection(org: str, namespace: str, owner: str, wid: UUID, cid: UUID) -> Any:
        return CurrentConnection(ReaderConnection(owner, wid, cid, 9, "b" * 64), True)

    async def approval(*_key: Any) -> int:
        return 7

    async def standing(*_who: Any) -> None:
        return None

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject]

    directory = LiveSourceDirectory(
        source=source,
        connection=connection,
        enrollment=AsyncMock(return_value=None),
        worker=lambda _worker_id: worker,
        worker_approval=approval,
        fence_delivery=AsyncMock(),
        owner_standing=connected_accounts.worker_owner_standing,
    )
    monkeypatch.setattr(source_sync_worker, "current_directory", lambda: directory)
    monkeypatch.setattr(
        source_sync_worker, "current_routes", lambda: SimpleNamespace(permits=lambda *_: True)
    )
    monkeypatch.setattr(connected_accounts, "_standing", standing)
    monkeypatch.setattr(connected_accounts.aliases, "verified_spellings", spellings)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(settings, "knowledge_source_worker_copy_concurrency", 1)
    return worker


def _owner_writes(ch_client: Any, org: str) -> None:
    """The owner's writer grant in the namespace, which every turn reads."""
    ch_client.insert(
        "loom.namespace_grants",
        [[org, TEAM, OWNER, "writer", "ada", 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )


async def _connected(work: Any) -> Any:
    """`work()` with this process's ClickHouse client connected, as a worker's is."""
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    try:
        return await work()
    finally:
        await ch.disconnect()


async def _pass(org: str) -> Any:
    from server.knowledge.app import source_sync

    return await source_sync.run_sync(org=org, namespace=TEAM)


def test_a_requested_refresh_reads_every_selected_resource_once(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a refresh request leaves a `snapshot` copy unread, when a pass the
    document bound cuts clears the request or the next pass reads a resource again, when
    the complete turn leaves the request waiting, or when a paused source takes a turn."""
    from server.settings import settings

    base = control_plane_url
    org = worker_source_org(unique_org("wsc-refresh"))
    _store(_registration(org))
    _owner_writes(ch_client, org)
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    at = {"org": org, "namespace": TEAM, "name": "handbook"}

    async def passes(n: int) -> None:
        for _ in range(n):
            await _pass(org)

    # The first pass copies every resource; a second finds nothing due.
    asyncio.run(_connected(lambda: passes(2)))
    assert channel.reads() == sorted(RESOURCES)
    channel.calls.clear()
    asked = _post(base, admin, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    stamp = _requested(ch_client, org, TEAM, "handbook")
    assert stamp
    # Two documents a pass: the first pass is cut and keeps the request.
    monkeypatch.setattr(settings, "knowledge_source_mirror_documents_per_pass", 2)
    asyncio.run(_connected(lambda: passes(1)))
    assert len(channel.reads()) == 2
    assert _requested(ch_client, org, TEAM, "handbook") == stamp
    asyncio.run(_connected(lambda: passes(1)))
    assert channel.reads() == sorted(RESOURCES)
    # The turn that reached the last resource was complete: the request is cleared, and
    # a further pass reads nothing.
    asyncio.run(_connected(lambda: passes(2)))
    assert channel.reads() == sorted(RESOURCES)
    assert _requested(ch_client, org, TEAM, "handbook") == ""

    # Paused, the source takes no turn and no request reaches the worker.
    paused = _post(base, admin, "knowledge.source.update", {**at, "paused": True})
    assert paused.status_code == 200 and paused.json()["copies"] == "kept", paused.text[:300]
    channel.calls.clear()
    asyncio.run(_connected(lambda: passes(2)))
    assert channel.calls == []
    # Its stored copies stay stored, and a removal says they are being removed.
    removed = _post(base, admin, "knowledge.source.remove", {**at, "confirm": "handbook"})
    assert removed.status_code == 200 and removed.json()["copies"] == "retiring", removed.text


def test_a_paused_registered_source_takes_no_turn_and_calls_no_upstream(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
) -> None:
    """Fails when a pass over a paused registration sends the worker any request, or
    records a turn for it; resumed, the same source is read on the next pass."""
    base = control_plane_url
    org = worker_source_org(unique_org("wsc-no-turn"))
    _store(_registration(org, paused=True))
    _owner_writes(ch_client, org)

    async def passes(n: int) -> None:
        for _ in range(n):
            await _pass(org)

    asyncio.run(_connected(lambda: passes(2)))
    assert channel.calls == []
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    shown = _entry(base, admin, org, TEAM, "handbook")
    assert shown["paused"] is True and shown["worker"]["last_synced_at"] == ""
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    resumed = _post(base, admin, "knowledge.source.update", {**at, "paused": False})
    assert resumed.status_code == 200, resumed.text[:300]
    asyncio.run(_connected(lambda: passes(1)))
    assert channel.reads() == sorted(RESOURCES)
    assert _entry(base, admin, org, TEAM, "handbook")["worker"]["status"] == "ok"


def _copies(ch_client: Any, org: str, source_id: str) -> list[tuple[Any, ...]]:
    """The live copies of the registration, each with its text's digest and its time."""
    return list(
        ch_client.query(
            "SELECT source_uri, content_sha256, ingested_at FROM loom.documents FINAL "
            "WHERE org = {org:String} AND has(tags, {tag:String}) AND superseded_at IS NULL "
            "ORDER BY source_uri",
            parameters={"org": org, "tag": f"source-id:{source_id}"},
        ).result_rows
    )


def test_a_pause_lands_in_the_middle_of_a_turn(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    channel: _Channel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when, after a pause another replica wrote while a turn was inside a read,
    the turn starts another request, writes the read's document or its state, or retires
    or changes a stored copy; and, over a hundred alternations of pause and resume
    against a looping pass, when any request starts after the turn read the pause."""
    from server.knowledge.domain.mcp_worker_source import decode_worker_source
    from server.knowledge.store import sources
    from server.settings import settings

    base = control_plane_url
    org = worker_source_org(unique_org("wsc-chaos"))
    row = _registration(org)
    _store(row)
    _owner_writes(ch_client, org)
    admin = mint_test_token(org=org, namespaces=[TEAM], roles=["admin"], subject="ada")
    at = {"org": org, "namespace": TEAM, "name": "handbook"}
    asyncio.run(_connected(lambda: _pass(org)))
    stored = _copies(ch_client, org, row.source_id)
    assert len(stored) == len(RESOURCES) and channel.reads() == sorted(RESOURCES)
    asked = _post(base, admin, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:300]
    stamp = _requested(ch_client, org, TEAM, "handbook")
    channel.calls.clear()

    async def paused_inside_a_read() -> None:
        channel.entered, channel.release = asyncio.Event(), asyncio.Event()
        turn = asyncio.create_task(_pass(org))
        await asyncio.wait_for(channel.entered.wait(), 60)
        # The server under test is the second replica: its handler writes the pause.
        paused = await asyncio.to_thread(
            _post, base, admin, "knowledge.source.update", {**at, "paused": True}
        )
        assert paused.status_code == 200, paused.text[:300]
        channel.release.set()
        await asyncio.wait_for(turn, 120)
        channel.entered = channel.release = None

    asyncio.run(_connected(paused_inside_a_read))
    # The read in flight finished and no request followed it.
    assert len(channel.calls) == 1 and channel.after_pause == []
    # No write followed the pause: the copies are as they were and the request still waits.
    assert _copies(ch_client, org, row.source_id) == stored
    assert _requested(ch_client, org, TEAM, "handbook") == stamp
    assert _entry(base, admin, org, TEAM, "handbook")["paused"] is True

    # A hundred alternations against a looping pass. Every pass over the resumed source
    # checks each stored copy (the stale window is zero), so each resume lets a request
    # start: the pause that follows is written once one has, and the resume after it
    # once a pass has ended.
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 0)
    channel.calls.clear()

    async def alternations() -> int:
        held = await sources.get_source(org, TEAM, "handbook")
        assert held is not None
        config, selection = decode_worker_source(held)
        channel.asked, ended = asyncio.Event(), asyncio.Event()
        done = False
        seen = 0

        async def looping() -> None:
            while not done:
                await _pass(org)
                ended.set()

        loop = asyncio.create_task(looping())
        for i in range(100):
            flag = i % 2 == 1  # resumed first: the source was left paused above
            moved = ended if flag else channel.asked
            moved.clear()
            await sources.insert_worker_registration(
                _registration_of(held, config.model_copy(update={"paused": flag}), selection)
            )
            await asyncio.wait_for(moved.wait(), 120)
            seen += 1
        done = True
        await asyncio.wait_for(loop, 120)
        channel.asked = None
        return seen

    assert asyncio.run(_connected(alternations)) == 100
    # Every resume let a request start, and none started after the turn read a pause.
    assert len(channel.calls) >= 50
    assert channel.after_pause == []
    assert len(_copies(ch_client, org, row.source_id)) == len(RESOURCES)


def _registration_of(held: Any, config: Any, selection: Any) -> Any:
    """The next version of the registration `held`, holding `config`."""
    import dataclasses

    from server.knowledge.domain.mcp_worker_source import encode_worker_source

    row = encode_worker_source(
        org=held.org,
        namespace=held.namespace,
        name=held.name,
        source_id=UUID(held.source_id),
        owner=held.owner_subject,
        config=config,
        selection=selection,
    )
    return dataclasses.replace(row, created_at=held.created_at, created_by=held.created_by)
