"""A mail source's personal-mailbox guard over HTTP, against ClickHouse and a running server:
each rule refuses at `knowledge.source.worker_assign`, its preview,
`knowledge.source.update` and a turn's claim, naming the rule and never whose address
matched. An address that only an account's verified email, the address history (a
hard-deleted owner) or an erased person's keep-out entry holds is refused at assignment, as
are an erased user's verified email and alias, a mailbox converted from a user mailbox at
the update and the pass after its evidence, and a person found after registration at the
next pass, when a put of a thread from that mailbox is refused too and the threads kept
stay. A push session's thread from a mailbox the guard does not admit is stored nothing of
and counted `mailbox_refused`, and the session's report of a mailbox, with no type and no
credential reach, refuses it until a person admin acknowledges the credential. An
attestation or an acknowledgement from a service token over HTTP, or from a
person's token over MCP, is refused 403 `person_only` and writes nothing. A thread of a
mirrored mail source is stored with its list only when the list hashes to its mailbox's
member report. A mail upload for a mailbox from a writer who is no admin of the namespace
is refused 403, one an admin declares for a mailbox no mail source of the namespace names
is refused 422 with its text, and one declared for none that holds no thread of the
uploader's fails `mail_not_own`; none writes a document. An upload of a person's own
thread is listed to them, signed in by their address, and to nobody else, and the same file
uploaded again ends ready over the stored thread. Under the Postgres authority,
the guard reads each person store that authority holds (the SCIM users, the accounts and
the alias rows) from its head."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from loom.push_session import PushDocument, PushSession

from server.auth import alias_rows, scim
from server.core import pg
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import mail_access, mail_guard
from server.knowledge.domain import email_thread
from server.knowledge.domain import mail_guard as rules
from tests.integration import _in_process
from tests.integration._eventually import wait_until
from tests.integration._resources import (
    register_rows,
    require_mirrored_sources,
    seed_namespaces,
    unique_org,
)
from tests.integration.test_push_contract import PUSH, _agent, _copies, _sync
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    POLL,
    WORKER,
    _post,
    _upload,
)

NAME = "help-desk"
ADMIN = "dana@example.com"  # a person holding admin on the namespace


def _box(local: str) -> str:
    """A mailbox address no other test names: the person stores' cell-wide rows (the
    provisioning users, the history under the cell's org) are shared by every test."""
    return f"{local}.{uuid.uuid4().hex[:8]}@example.com"


def _home(base: str, mint: Any, ch_client: Any, worker_source_org: Any, label: str) -> Any:
    """A fresh org whose agent home holds the worker subject's grant: the org, the host's
    admin token (a person's, who declares the upstream's rights), the worker's token
    and a writer's token."""
    org = worker_source_org(unique_org(label))
    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": HOME, "owner_email": WORKER, "tags": ["machine:fleet"]}],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint(org=org, namespaces=[HOME], roles=["admin"], subject=HOST, is_service_account=False)
    worker = mint(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER)
    writer = mint(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    return org, host, worker, writer


def _assignment(
    org: str, *boxes: str, access: str | None = "namespace", **mail: Any
) -> dict[str, Any]:
    """The mail source's assignment, sent `access` (none for None, which a new mail source
    reads as mirrored). The guard's cases check the mailboxes, not who reads a thread, so
    they assign a source every reader of the namespace reads: it holds its threads to no
    list, and a server with mirrored sources off takes it too."""
    return {
        "org": org,
        "namespace": HOME,
        "name": NAME,
        "worker_subject": WORKER,
        **({"upstream_rights": "none"} if access == "namespace" else {}),
        "reader": "pages",
        "ref": "help-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "inbox"}],
        "shape": "email_thread",
        "mailboxes": list(boxes),
        **({"access": access} if access is not None else {}),
        **mail,
    }


def _confirmed(base: str, host: str, assignment: dict[str, Any]) -> dict[str, Any]:
    """`assignment` with the preview_sha256 its preview answers, which a new mail source
    every reader of the namespace reads is confirmed by, and the acknowledgement of who
    reads it."""
    preview = _post(base, host, "knowledge.source.worker_assign_preview", assignment)
    assert preview.status_code == 200, preview.text[:400]
    shown = preview.json()
    return {
        **assignment,
        "preview_sha256": shown["preview_sha256"],
        "collection_wide_ack": shown["ack_hash"],
    }


def _assigned(base: str, host: str, org: str, *boxes: str) -> list[dict[str, Any]]:
    """The mail source assigned with `boxes`, confirmed by its preview: the mailboxes its
    answer shows."""
    sent = _confirmed(base, host, _assignment(org, *boxes))
    made = _post(base, host, "knowledge.source.worker_assign", sent)
    assert made.status_code == 200, made.text[:400]
    return list(made.json()["mailboxes"])


def _person(ch_client: Any, org: str, address: str) -> str:
    """An account of `org` whose verified email is `address`, under a login handle that is
    no address: the handle, which no answer may name."""
    handle = f"kim-{uuid.uuid4().hex[:8]}"
    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": handle, "owner_email": handle, "contact_email": address}],
    )
    return handle


def _held_once(ch_client: Any, org: str, address: str) -> None:
    """`address` in the address history alone: a provisioned owner since hard-deleted."""
    ch_client.command(
        "INSERT INTO loom.person_address_history"
        " (org, address_sha256, source, first_seen_at, last_seen_at, version)"
        " SELECT {org:String}, {h:String}, 'provisioning', now64(3), now64(3), 1",
        parameters={"org": org, "h": person_hash(org, "email", address)},
    )


def _erased(ch_client: Any, org: str, address: str) -> None:
    """`address` in an erased person's keep-out entry alone."""
    ch_client.command(
        "INSERT INTO loom.speaker_suppressions (org, namespace, entry_id, erasure_id,"
        " email_sha256, slack_id_sha256, name_sha256, title_token_sha256, state, version)"
        " SELECT {org:String}, {ns:String}, {entry:String}, generateUUIDv4(), [{h:String}],"
        " emptyArrayString(), emptyArrayString(), emptyArrayString(), 'removed', 1",
        parameters={
            "org": org,
            "ns": HOME,
            "entry": uuid.uuid4().hex,
            "h": person_hash(org, "email", address),
        },
    )


def _refused(answer: httpx.Response, reason: str) -> dict[str, str]:
    """The refused mailboxes of a 422, {address: rule}, each with the rule's own text."""
    assert answer.status_code == 422, answer.text[:400]
    detail = answer.json()["detail"]
    assert detail["reason"] == reason, detail
    for box in detail["mailboxes"]:
        assert box["text"] == rules.REFUSAL_TEXT[box["rule"]].format(address=box["address"])
    return {box["address"]: box["rule"] for box in detail["mailboxes"]}


def _claimed(base: str, worker: str, org: str, *features: str) -> dict[str, Any]:
    """A claim of the source, listing `features` as the worker's protocol words."""
    poll = {"org": org, **POLL, "features": list(features)}
    answer = _post(base, worker, "knowledge.source.worker.claim", poll)
    assert answer.status_code == 200, answer.text[:400]
    turn = answer.json()
    assert turn["status"] == "claimed", answer.text[:400]
    assert "mail_sources" in turn["server_features"]
    return dict(turn)


def _withheld(turn: dict[str, Any]) -> dict[str, str]:
    return {box["address"]: box["withheld"] for box in turn["source"]["mailboxes"]}


def _end(base: str, worker: str, org: str, turn: dict[str, Any], **report: Any) -> None:
    """The turn's last commit, carrying `report` (its `mailbox_evidence`)."""
    at = {"org": org, "namespace": HOME, "name": NAME}
    done = _post(
        base,
        worker,
        "knowledge.source.worker.commit",
        {**at, "claim": turn["claim"], "seq": 1, "done": True, "listing": "complete", **report},
    )
    assert done.status_code == 200, done.text[:400]


def _next(base: str, worker: str, writer: str, org: str, *features: str) -> dict[str, Any]:
    """The next turn, which a writer of the namespace asks for."""
    at = {"org": org, "namespace": HOME, "name": NAME}
    asked = _post(base, writer, "knowledge.source.sync_now", at)
    assert asked.status_code == 200, asked.text[:400]
    return _claimed(base, worker, org, *features)


def _evidence(address: str, type: str = "shared", **over: str) -> dict[str, str]:
    return {"address": address, "type": type, "credential_scope": "mailboxes", **over}


def test_a_persons_address_in_any_store_is_refused_at_assignment(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when an address only one person store holds is admitted, its sub-address
    form passes, the answer names whose address matched, or a refused assignment writes a
    source."""
    base = control_plane_url
    org, host, _worker, _writer = _home(base, mint_test_token, ch_client, worker_source_org, "mg")
    shared = _box("help")
    person = _box("kim")
    handle = _person(ch_client, org, person)
    departed, erased = _box("gone"), _box("left")
    _held_once(ch_client, org, departed)
    _erased(ch_client, org, erased)
    local, domain = person.split("@")
    for box in (person, f"{local}+desk@{domain}", departed, erased):
        sent = _confirmed(base, host, _assignment(org, shared, box))
        answer = _post(base, host, "knowledge.source.worker_assign", sent)
        assert _refused(answer, "personal_mailbox") == {box: "person_address"}, box
        assert handle not in answer.text
    listed = _post(base, host, "knowledge.source.list", {"org": org, "namespace": HOME})
    assert listed.status_code == 200 and listed.json()["sources"] == [], listed.text[:400]

    # The preview answers the same verdicts and writes nothing.
    preview = _post(
        base,
        host,
        "knowledge.source.worker_assign_preview",
        _assignment(org, shared, person),
    )
    assert preview.status_code == 200, preview.text[:400]
    shown = {box["address"]: (box["verdict"], box["rule"]) for box in preview.json()["mailboxes"]}
    assert shown == {
        shared: ("pending", "mailbox_pending"),
        person: ("refused", "person_address"),
    }
    assert handle not in preview.text
    listed = _post(base, host, "knowledge.source.list", {"org": org, "namespace": HOME})
    assert listed.json()["sources"] == [], listed.text[:400]


def test_an_erased_persons_email_and_alias_stay_refused(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a user erasure leaves an address of the person's that the guard admits:
    the verified email of their account, or an alias of theirs, whose row the erasure
    deletes after it records the address in the history."""
    base = control_plane_url
    org, host, _worker, _writer = _home(base, mint_test_token, ch_client, worker_source_org, "mge")
    shared, email, alias = _box("help"), _box("kim"), _box("kim-home")
    handle = _person(ch_client, org, email)
    ch_client.insert(
        "loom.person_aliases",
        [[org, handle, alias, "admin", "pending", "ops", None, 1]],
        column_names=[
            "org",
            "person",
            "address",
            "origin",
            "state",
            "entered_by",
            "proved_at",
            "version",
        ],
    )
    admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject="olga"
    )
    erased = httpx.post(
        f"{base}/v1/erasure.request",
        json={
            "org": org,
            "scope_type": "user_id",
            "scope_value": handle,
            "requester": "ops@example.com",
        },
        headers={"Authorization": f"Bearer {admin}"},
        timeout=180,
    )
    assert erased.status_code == 200, erased.text[:400]
    assert erased.json()["status"] == "completed", erased.text[:400]
    kept = ch_client.query(
        "SELECT count() FROM loom.person_address_history FINAL"
        " WHERE org = {org:String} AND address_sha256 = {h:String} AND source = 'alias'",
        parameters={"org": org, "h": person_hash(org, "email", alias)},
    ).result_rows[0][0]
    assert kept == 1
    for box in (email, alias):
        sent = _confirmed(base, host, _assignment(org, shared, box))
        answer = _post(base, host, "knowledge.source.worker_assign", sent)
        assert _refused(answer, "personal_mailbox") == {box: "person_address"}, box
        assert handle not in answer.text


def test_each_evidence_rule_refuses_at_the_update_and_withholds_at_the_pass(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mailbox is read before the worker reports its evidence, or when the
    evidence of a user mailbox, a converted one, a credential that reaches more or no type
    is admitted at the update or at the next pass."""
    base = control_plane_url
    org, host, worker, writer = _home(base, mint_test_token, ch_client, worker_source_org, "mg")
    ok, user, converted, wide, untyped, unmapped = (
        _box(n) for n in ("help", "user", "conv", "wide", "untyped", "unmapped")
    )
    boxes = (ok, user, converted, wide, untyped, unmapped)
    # At a first assignment no evidence is stored: every mailbox waits for it.
    shown = _assigned(base, host, org, *boxes)
    assert {box["rule"] for box in shown} == {"mailbox_pending"}
    turn = _claimed(base, worker, org)
    assert _withheld(turn) == dict.fromkeys(boxes, "mailbox_pending")
    report = [
        _evidence(ok),
        _evidence(user, "user"),
        _evidence(converted, converted_from="user"),
        _evidence(wide, credential_scope="wider"),
        _evidence(untyped, ""),
    ]
    _end(base, worker, org, turn, mailbox_evidence=report)

    refused = {
        user: "user_mailbox",
        converted: "converted_mailbox",
        wide: "credential_too_wide",
        untyped: "mailbox_evidence_missing",
    }
    update = {"org": org, "namespace": HOME, "name": NAME, "mailboxes": list(boxes)}
    answer = _post(base, host, "knowledge.source.update", update)
    assert _refused(answer, "personal_mailbox") == refused
    # The assignment made again refuses them too, and its preview shows each verdict.
    again = _assignment(org, *boxes)
    answer = _post(base, host, "knowledge.source.worker_assign", again)
    assert _refused(answer, "personal_mailbox") == refused
    preview = _post(base, host, "knowledge.source.worker_assign_preview", again)
    assert preview.status_code == 200, preview.text[:400]
    shown = {box["address"]: (box["verdict"], box["rule"]) for box in preview.json()["mailboxes"]}
    assert shown == {
        ok: ("ok", ""),
        **{box: ("refused", rule) for box, rule in refused.items()},
        unmapped: ("pending", "mailbox_unmapped"),
    }
    turn = _next(base, worker, writer, org)
    assert _withheld(turn) == {
        ok: "",
        user: "mailbox_refused:user_mailbox",
        converted: "mailbox_refused:converted_mailbox",
        wide: "mailbox_refused:credential_too_wide",
        untyped: "mailbox_refused:mailbox_evidence_missing",
        unmapped: "mailbox_unmapped",
    }
    _end(base, worker, org, turn)


def test_a_person_found_after_registration_is_withheld_at_the_next_pass(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mailbox admitted on its evidence is still read once a person's account
    holds its address, or when the update admits it."""
    base = control_plane_url
    org, host, worker, writer = _home(base, mint_test_token, ch_client, worker_source_org, "mg")
    shared = _box("help")
    _assigned(base, host, org, shared)
    turn = _claimed(base, worker, org)
    _end(base, worker, org, turn, mailbox_evidence=[_evidence(shared)])
    turn = _next(base, worker, writer, org)
    assert _withheld(turn) == {shared: ""}
    _end(base, worker, org, turn)

    handle = _person(ch_client, org, shared)
    turn = _next(base, worker, writer, org)
    assert _withheld(turn) == {shared: "mailbox_refused:person_address"}
    assert handle not in json.dumps(turn)
    _end(base, worker, org, turn)
    update = {"org": org, "namespace": HOME, "name": NAME, "mailboxes": [shared]}
    answer = _post(base, host, "knowledge.source.update", update)
    assert _refused(answer, "personal_mailbox") == {shared: "person_address"}
    assert handle not in answer.text


def _record(mailbox: str, document_id: str) -> dict[str, Any]:
    """The record of a one-message thread read from `mailbox`."""
    message = {
        "message_id": f"<{document_id}@example.com>",
        "subject": "Launch plan",
        "sender": {"name": "Ana Ruiz", "email": "ana@example.com"},
        "sent_at": "2026-03-01T09:00:00Z",
        "body_text": "Shall we launch on Monday?",
    }
    return {"mailbox": mailbox, "messages": [message]}


def _thread(
    base: str,
    worker: str,
    org: str,
    turn: dict[str, Any],
    mailbox: str,
    document_id: str,
    **fields: Any,
) -> dict[str, Any]:
    """The answer to a put of a one-message thread read from `mailbox`, with the put's
    other `fields` (its `access` list)."""
    text = json.dumps(_record(mailbox, document_id))
    at = {"org": org, "namespace": HOME, "name": NAME, "claim": turn["claim"]}
    put = _upload(document_id, text, title="", mime_type=email_thread.MEDIA_TYPE, **fields)
    answer = _post(base, worker, "knowledge.source.worker.put", {**at, **put})
    assert answer.status_code == 200, answer.text[:400]
    return dict(answer.json())


def _kept(base: str, worker: str, org: str, turn: dict[str, Any]) -> list[str]:
    """The documents the source holds a copy of."""
    at = {"org": org, "namespace": HOME, "name": NAME, "claim": turn["claim"]}
    listed = _post(base, worker, "knowledge.source.worker.stored", at)
    assert listed.status_code == 200, listed.text[:400]
    return sorted(item["document_id"] for item in listed.json()["items"])


def test_a_thread_is_stored_only_from_a_mailbox_the_guard_admits(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a put of a thread from a mailbox the source does not name, one still
    pending, or one whose address became a person's during the turn is stored or answered
    without its rule, or when the threads stored before the mailbox was refused are not
    kept."""
    base = control_plane_url
    org, host, worker, writer = _home(base, mint_test_token, ch_client, worker_source_org, "mt")
    shared, unnamed = _box("help"), _box("sales")
    _assigned(base, host, org, shared)
    turn = _claimed(base, worker, org)
    assert email_thread.PUT_FEATURE in turn["server_features"]
    pending = _thread(base, worker, org, turn, shared, "conv-1")
    assert (pending["status"], pending["reason"]) == ("mailbox_refused", "mailbox_pending")
    other = _thread(base, worker, org, turn, unnamed, "conv-2")
    assert (other["status"], other["reason"]) == ("mailbox_refused", "mailbox_unnamed")
    assert _kept(base, worker, org, turn) == []
    _end(base, worker, org, turn, mailbox_evidence=[_evidence(shared)])

    turn = _next(base, worker, writer, org)
    assert _thread(base, worker, org, turn, shared, "conv-1")["status"] == "stored"
    handle = _person(ch_client, org, shared)
    racing = _thread(base, worker, org, turn, shared, "conv-3")
    assert (racing["status"], racing["reason"]) == ("mailbox_refused", "person_address")
    assert handle not in json.dumps(racing)
    _end(base, worker, org, turn)

    turn = _next(base, worker, writer, org)
    assert _withheld(turn) == {shared: "mailbox_refused:person_address"}
    assert _kept(base, worker, org, turn) == ["conv-1"]
    _end(base, worker, org, turn)


def _pushed(mailbox: str, document_id: str) -> PushDocument:
    """A push session's document: a one-message thread read from `mailbox`."""
    thread = _record(mailbox, document_id)
    return {
        "id": document_id,
        "title": "",
        "revision": "r1",
        "shape": "email_thread",
        "thread": thread,
    }


async def test_a_pushed_thread_from_a_mailbox_the_guard_does_not_admit_is_refused_and_counted(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a push session's thread from a mailbox the source does not name, one
    still pending, or one the session reported with neither a type nor a credential's
    reach is stored, or the session counts it other than `mailbox_refused`; or when that
    report admits the mailbox without a person admin's acknowledgement."""
    base = control_plane_url
    org, host, worker, _writer = _home(base, mint_test_token, ch_client, worker_source_org, "mq")
    shared, unnamed = _box("help"), _box("sales")
    sent = _confirmed(base, host, {**_assignment(org, shared), **PUSH})
    made = _post(base, host, "knowledge.source.worker_assign", sent)
    assert made.status_code == 200, made.text[:400]
    async with _agent(base, org, worker) as agent:
        async with PushSession(agent, namespace=HOME, source=NAME) as push:
            await push.put(_pushed(shared, "conv-1"))
            await push.put(_pushed(unnamed, "conv-2"))
            first = await push.finish()
        assert (first.written, first.refused) == (0, {"mailbox_refused": 2})
        # The session's last commit reported the mailbox as a push does, reading no
        # directory: refused until a person admin acknowledges the credential.
        (box,) = _sync(base, host, org)["mailboxes"]
        assert (box["verdict"], box["rule"]) == ("refused", "credential_too_wide"), box
        assert (box["evidence"]["type"], box["evidence"]["credential_scope"]) == ("", "")
        async with PushSession(agent, namespace=HOME, source=NAME) as push:
            await push.put(_pushed(shared, "conv-1"))
            second = await push.finish()
        assert (second.written, second.refused) == (0, {"mailbox_refused": 1})
    assert _copies(base, worker, org) == 0


def test_a_mirrored_thread_is_stored_only_with_the_list_its_mailboxs_report_names(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a thread of a mirrored mail source is written with a list its mailbox's
    member report does not name, or when one whose list the report names is not stored
    with that list beside its copy."""
    base = control_plane_url
    org, host, worker, writer = _home(base, mint_test_token, ch_client, worker_source_org, "mm")
    require_mirrored_sources(base, host)
    shared = _box("help")
    members = ("ana@example.com", "ben@example.com")
    # A new mail source sent no access is mirrored.
    made = _post(
        base, host, "knowledge.source.worker_assign", _assignment(org, shared, access=None)
    )
    assert made.status_code == 200, made.text[:400]
    turn = _claimed(base, worker, org, mail_access.MEMBERS_FEATURE)
    assert mail_access.FEATURE in turn["server_features"]
    report = {
        "address": shared,
        "members_sha256": mail_access.members_sha256(members),
        "members_n": len(members),
        "complete": True,
    }
    _end(base, worker, org, turn, mailbox_evidence=[_evidence(shared)], mailbox_members=[report])

    turn = _next(base, worker, writer, org, mail_access.MEMBERS_FEATURE)
    checked_at = datetime.now(UTC).isoformat()
    listed = {"emails": list(members), "checked_at": checked_at}
    stored = _thread(base, worker, org, turn, shared, "conv-1", access=listed)
    assert stored["status"] == "stored", stored
    more = {"emails": [*members, "cy@example.com"], "checked_at": checked_at}
    refused = _thread(base, worker, org, turn, shared, "conv-2", access=more)
    assert refused["status"] == "access_mismatch", refused
    assert _kept(base, worker, org, turn) == ["conv-1"]
    rows = ch_client.query(
        "SELECT access_json FROM loom.documents FINAL WHERE org = {org:String}"
        " AND JSONExtractString(metadata, 'thread_key') != '' AND superseded_at IS NULL",
        parameters={"org": org},
    ).result_rows
    assert [json.loads(row[0])["emails"] for row in rows] == [list(members)]
    _end(base, worker, org, turn)


def _mcp(base: str, token: str, op: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The result of one call of the generic op tool over MCP."""
    answer = httpx.post(
        f"{base}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}},
        },
        headers={
            "Authorization": f"Bearer {token}",
            "Mcp-Session-Id": uuid.uuid4().hex,
            "Accept": "application/json, text/event-stream",
        },
        timeout=30,
    )
    assert answer.status_code == 200, answer.text[:400]
    return dict(answer.json()["result"])


def _card_mail(ch_client: Any, org: str) -> dict[str, Any]:
    rows = ch_client.query(
        "SELECT mail FROM loom.knowledge_source_cards FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND mail != ''",
        parameters={"org": org, "ns": HOME},
    ).result_rows
    (row,) = rows
    return dict(json.loads(row[0]))


def test_an_attestation_only_a_person_gives_over_http(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a service token over HTTP, or a person's token over MCP, attests a
    mailbox, withdraws an attestation or acknowledges a wide credential, or when such a
    refused call writes to the card."""
    base = control_plane_url
    org, host, _worker, _writer = _home(base, mint_test_token, ch_client, worker_source_org, "mg")
    shared = _box("help")
    _assigned(base, host, org, shared)
    before = _card_mail(ch_client, org)
    attest = {"address": shared, "purpose": "Support queue", "owner": "Support team"}
    bot = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="sa:attester")
    acts: list[dict[str, Any]] = [
        {"mailbox_attestations": [attest]},
        {"mailbox_attestations": [{"address": shared, "withdraw": True}]},
        {"mailbox_credential_ack": True},
    ]
    at = {"org": org, "namespace": HOME, "name": NAME}
    for act in acts:
        for op, body in (
            ("knowledge.source.worker_assign", _assignment(org, shared, **act)),
            ("knowledge.source.update", {**at, **act}),
        ):
            answer = _post(base, bot, op, body)
            assert answer.status_code == 403, (op, act, answer.text[:400])
            detail = answer.json()["detail"]
            assert (detail["reason"], detail["refused_action"]) == (
                "person_only",
                "mailbox_attestation",
            )
            assert "--attest-mailbox" in detail["message"], detail
    person = mint_test_token(
        org=org, namespaces=[HOME], roles=["admin"], subject=ADMIN, is_service_account=False
    )
    for act in acts:
        result = _mcp(base, person, "knowledge.source.update", {**at, **act})
        assert result.get("isError") is True, (act, result)
        assert "--attest-mailbox" in str(result), (act, result)
    assert _card_mail(ch_client, org) == before

    # The preview takes the registrant's attestation and writes nothing.
    preview = _post(
        base,
        host,
        "knowledge.source.worker_assign_preview",
        _assignment(org, shared, mailbox_attestations=[attest]),
    )
    assert preview.status_code == 200, preview.text[:400]
    (box,) = preview.json()["mailboxes"]
    assert (box["address"], box["purpose"]) == (shared, "Support queue")
    assert _card_mail(ch_client, org) == before


async def test_under_the_postgres_authority_each_person_store_is_read_on_its_head() -> None:
    """Fails when, under the Postgres authority, the guard misses an address that only one
    store holds: an org's own SCIM user, by its email or by an entry's address; an
    account's login handle or its verified email; the spelling a released account keeps; a
    pending or a removed alias. Or when it counts an address none of them holds. Each read is
    the statement `server/auth/pg_scim.py`, `server/auth/pg_alias_rows.py` and the
    registry's head run on a real Postgres."""
    pg.enabled() or pytest.skip("the Postgres authority's SCIM users, accounts and alias rows")
    async with _in_process.stores() as ch:
        org = unique_org("mg-pg")
        user, entry, handle, verified, released, pending, removed, free = (
            _box(n) for n in ("user", "entry", "lee", "lee-mail", "gone", "desk", "old", "free")
        )
        # The email keys the user's id; the entry is found among its addresses alone.
        await scim.create(
            user, user, active=True, emails=[{"value": entry, "type": "work"}], org=org
        )
        now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
        account = {"password_hash": "", "description": "", "tags": [], "visibility": "private"}
        await register_rows(
            ch,
            [
                {
                    **account,
                    "org": org,
                    "namespace": "home-lee",
                    "owner_email": handle,
                    "contact_email": verified,
                    "active": True,
                    "created_at": now,
                    "updated_at": now,
                },
                {
                    **account,
                    "org": org,
                    "namespace": "home-gone",
                    "owner_email": "",
                    "contact_email": "",
                    "released_aliases": [released],
                    "active": False,
                    "created_at": now,
                    "updated_at": now,
                },
            ],
        )
        await alias_rows.claim(org, handle, pending, entered_by="ops")
        await alias_rows.claim(org, handle, removed, entered_by="ops")
        await alias_rows.remove(org, handle, removed)

        held = (user, entry, handle, verified, released, pending, removed)
        facts = await mail_guard.facts_for(org, [*held, free])
        assert facts.readable
        found = {a for a in (*held, free) if a in facts.person_forms}
        assert found == set(held)


def _eml(sender: str, to: str) -> bytes:
    """One message from `sender` to `to`, as a `.eml` file."""
    return (
        f"From: {sender}\r\nTo: {to}\r\nDate: Tue, 3 Feb 2026 09:00:00 +0000\r\n"
        f"Subject: Launch plan\r\nMessage-ID: <{uuid.uuid4().hex}@example.com>\r\n"
        "Content-Type: text/plain\r\n\r\nShall we launch on Monday?\r\n"
    ).encode()


def _mail_upload(base: str, token: str, org: str, data: bytes) -> str:
    """`data` uploaded as a `.eml` file into the agent home; its upload id."""
    r = httpx.post(
        f"{base}/v1/knowledge.upload",
        params={
            "org": org,
            "namespace": HOME,
            "filename": "thread.eml",
            "content_type": "message/rfc822",
            "sha256": hashlib.sha256(data).hexdigest(),
        },
        content=data,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    assert r.status_code == 201, r.text[:300]
    assert r.json()["format"] == "mail"
    return str(r.json()["upload_id"])


def _documents_under(base: str, token: str, org: str, prefix: str) -> list[str]:
    listed = _post(base, token, "knowledge.list", {"org": org, "namespace": HOME, "limit": 200})
    assert listed.status_code == 200, listed.text[:400]
    return [r["source_uri"] for r in listed.json()["rows"] if r["source_uri"].startswith(prefix)]


def _ended(base: str, token: str, org: str, asked: httpx.Response) -> dict[str, Any]:
    """The status of the ingestion `asked` queued, once it stops running. The ingest
    worker's pass runs here, a due job each: the server under test runs no worker."""
    from server.knowledge.workers import ingest

    assert asked.status_code == 200, asked.text[:400]
    job = asked.json()["ingestion_id"]
    status: dict[str, Any] = {}
    for _ in range(120):
        polled = _post(
            base,
            token,
            "knowledge.ingest_status",
            {"org": org, "namespace": HOME, "ingestion_id": job},
        )
        assert polled.status_code == 200, polled.text[:400]
        status = polled.json()
        if status["state"] not in ("pending", "processing"):
            break
        _in_process.run(ingest.run_pass)
        time.sleep(0.5)
    return status


def test_a_mail_upload_for_an_unnamed_mailbox_or_of_nobody_s_thread_writes_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a mail upload for a mailbox from a writer who is no admin of the
    namespace is queued or answered other than 403, when one an admin declares for a
    mailbox no mail source of the namespace names is queued, or answered without its text,
    or when an upload for the uploader's own threads that holds none of theirs publishes a
    document instead of failing `mail_not_own`."""
    base = control_plane_url
    org, host, _worker, _writer = _home(base, mint_test_token, ch_client, worker_source_org, "mu")
    shared = _box("help")
    _assigned(base, host, org, shared)

    def signed_in(role: str) -> str:
        """A person of the namespace holding `role`, who uploads and ingests the file: an
        upload is ingested by its uploader alone."""
        return str(
            mint_test_token(
                org=org,
                namespaces=[HOME],
                roles=[role],
                subject=_box("wes"),
                is_service_account=False,
                session_id=str(uuid.uuid4()),
            )
        )

    person, admin = signed_in("writer"), signed_in("admin")
    # The copies are the source's, which every member of the mailbox reads: a writer is
    # refused before any source is read.
    refused = _post(
        base,
        person,
        "knowledge.ingest",
        {
            "org": org,
            "namespace": HOME,
            "upload_id": _mail_upload(base, person, org, _eml(shared, shared)),
            "source_uri": "mail/refused",
            "mailbox": shared,
            "mail_source": NAME,
        },
    )
    assert refused.status_code == 403, refused.text[:400]
    assert refused.json()["detail"]["message"].startswith(
        "a namespace administrator uploads mail for a mailbox"
    )
    other = _box("sales")
    asked = _post(
        base,
        admin,
        "knowledge.ingest",
        {
            "org": org,
            "namespace": HOME,
            "upload_id": _mail_upload(base, admin, org, _eml(shared, shared)),
            "source_uri": "mail/unnamed",
            "mailbox": other,
            "mail_source": NAME,
        },
    )
    assert asked.status_code == 422, asked.text[:400]
    detail = asked.json()["detail"]
    assert detail["reason"] == "mailbox_unnamed", detail
    assert detail["message"] == (
        f"Mail source {NAME} does not name {other}; `loom knowledge source inspect "
        f"--namespace {HOME} --name {NAME}` lists its mailboxes"
    )
    nobody = _post(
        base,
        person,
        "knowledge.ingest",
        {
            "org": org,
            "namespace": HOME,
            "upload_id": _mail_upload(base, person, org, _eml(_box("ana"), shared)),
            "source_uri": "mail/own",
            "own_mail": True,
        },
    )
    status = _ended(base, person, org, nobody)
    assert (status["state"], status["error_code"]) == ("failed", "mail_not_own"), status
    assert _documents_under(base, host, org, "mail/") == []
    # Neither refused upload queued a job, so no copy of the source was written either.
    queued = ch_client.query(
        "SELECT count() FROM loom.knowledge_ingestions FINAL WHERE org = {org:String}"
        " AND source_uri IN ('mail/refused', 'mail/unnamed')",
        parameters={"org": org},
    ).result_rows
    assert queued == [(0,)]


def test_an_own_mail_upload_is_read_back_by_its_uploader_alone_and_again_is_unchanged(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a person signed in by their address cannot list the thread they uploaded
    as their own, when another person of the namespace can, or when the same file
    uploaded again fails instead of ending ready over the thread already stored."""
    base = control_plane_url
    org, _host, _worker, _writer = _home(base, mint_test_token, ch_client, worker_source_org, "mo")
    address, other = _box("kim"), _box("lee")
    _person(ch_client, org, address)

    def signed_in(subject: str) -> str:
        return str(
            mint_test_token(
                org=org,
                namespaces=[HOME],
                roles=["writer"],
                subject=subject,
                is_service_account=False,
                session_id=str(uuid.uuid4()),
            )
        )

    kim, lee = signed_in(address), signed_in(other)
    data = _eml(address, other)
    first: list[str] = []
    for run in range(2):
        asked = _post(
            base,
            kim,
            "knowledge.ingest",
            {
                "org": org,
                "namespace": HOME,
                "upload_id": _mail_upload(base, kim, org, data),
                "source_uri": "mail/kim",
                "own_mail": True,
            },
        )
        status = _ended(base, kim, org, asked)
        assert status["state"] == "ready", (run, status)
        assert status["coverage"]["threads"] == 1, (run, status)
        # The worker wrote the label and copy outside the serving process.
        seen = wait_until(
            lambda: _documents_under(base, kim, org, "mail/"),
            description="the uploader sees their own thread",
        )
        assert len(seen) == 1, run
        if run == 0:
            first = seen
        else:
            assert seen == first
    assert _documents_under(base, lee, org, "mail/") == []
