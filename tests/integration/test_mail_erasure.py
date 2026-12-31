"""A person erasure of a mail source's threads, against ClickHouse and a running server.

A person erasure of an outside sender by address takes their messages' words, name and
address out of every thread copy of the source and every revision below it, and the
thread whose every message is theirs keeps only placeholders; the preview names the mail
source of each copy. When the mailbox turns out to be a person's address, that person's
erasure takes their messages and the address out of the threads, the copies' `mailbox`
metadata with them, and keeps another sender's words.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from loom.erasure import speaker_request_from_preview

from server.knowledge.domain import email_thread
from server.knowledge.domain.speaker_text import PLACEHOLDER
from tests.integration import _speakers
from tests.integration.test_mail_guard_probes import (
    NAME,
    _assigned,
    _box,
    _claimed,
    _end,
    _evidence,
    _home,
    _next,
    _person,
)
from tests.integration.test_source_worker_turn_ch import HOME, _post, _upload

ANA = {"name": "Ana Ruiz", "email": "ana.ruiz@example.com"}  # no account of the org
CY = {"name": "Cy Park", "email": "cy.park@example.com"}
SHIP = "We ship the export on Friday after the review with the whole team."
DEMO = "Then the demo moves to Monday morning so that support can join."
REPLY = "Works for me, I will book the large room for the demo then."
STAGING = "I can start with the staging cluster next sprint if nobody objects."
LATER = "The staging cluster needs two more nodes before the load test runs."
# The terms the worker declares: outside senders' bodies are stored.
CONTRACT = {"terms": {"storage": "allowed", "outside_bodies": "allow"}}
START = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
_ROWS = (
    "SELECT content FROM loom.documents"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_HEAD = (
    "SELECT content, metadata FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
    " AND superseded_at IS NULL"
)


def _thread(
    base: str,
    worker: str,
    org: str,
    turn: dict[str, Any],
    mailbox: str,
    doc: str,
    said: list[tuple[dict[str, str], str]],
) -> str:
    """A thread from `mailbox` of one message for each (sender, words) of `said`, stored:
    its copy's address."""
    messages = [
        {
            "message_id": f"<{doc}-{n}@example.com>",
            "subject": "Export launch",
            "sender": sender,
            "to": [{"email": mailbox}],
            "sent_at": (START + timedelta(minutes=n)).isoformat(),
            "body_text": words,
        }
        for n, (sender, words) in enumerate(said, 1)
    ]
    text = json.dumps({"mailbox": mailbox, "messages": messages})
    at = {"org": org, "namespace": HOME, "name": NAME, "claim": turn["claim"]}
    put = _upload(doc, text, title="", mime_type=email_thread.MEDIA_TYPE)
    answer = _post(base, worker, "knowledge.source.worker.put", {**at, **put})
    assert answer.status_code == 200, answer.text[:400]
    assert answer.json()["status"] == "stored", answer.text[:400]
    return str(answer.json()["source_uri"])


def _erased(base: str, admin: str, org: str, address: str) -> list[dict[str, Any]]:
    """The erasure of the person at `address`, built from a new preview, completed with
    nothing left: the documents the preview listed."""
    request = {"org": org, "namespaces": [HOME], "identifiers": {"emails": [address]}}
    answer = _speakers.post(base, admin, "erasure.speaker_preview", request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@example.com", reference="T-4"
    )
    started = _speakers.post(base, admin, "erasure.request", {"org": org, **body})
    status = _speakers.finished(base, admin, org, started["erasure_id"])
    assert (status["status"], status["residue_count"]) == ("completed", 0), status
    return [d for block in answer["namespaces"] for d in block["documents"]]


def test_a_person_erasure_reaches_every_thread_of_a_mail_source(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    worker_source_org: Any,
) -> None:
    """Fails when a person erasure by address leaves a sender's words, name or address in
    a thread copy or a revision below it, takes another sender's words, writes a thread of
    only their messages with anything but placeholders, lists a copy without its mail
    source, or keeps a mailbox address that turned out to be the erased person's in the
    copies' metadata."""
    base = control_plane_url
    org, host, worker, writer = _home(base, mint_test_token, ch_client, worker_source_org, "me")
    shared = _box("help")
    ben = {"name": "Ben Ortiz", "email": shared}  # the mailbox, later found to be Ben's
    _assigned(base, host, org, shared)
    first = _claimed(base, worker, org)
    _end(base, worker, org, first, mailbox_evidence=[_evidence(shared)], contract=CONTRACT)
    turn = _next(base, worker, writer, org)
    both = _thread(
        base, worker, org, turn, shared, "conv-a", [(ANA, SHIP), (ben, DEMO), (CY, REPLY)]
    )
    theirs = _thread(base, worker, org, turn, shared, "conv-b", [(ANA, STAGING), (ANA, LATER)])
    _end(base, worker, org, turn)
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="ada")

    def rows(uri: str) -> list[str]:
        params = {"org": org, "ns": HOME, "uri": uri}
        return [str(c) for (c,) in ch_client.query(_ROWS, parameters=params).result_rows]

    def head(uri: str) -> tuple[str, dict[str, Any]]:
        params = {"org": org, "ns": HOME, "uri": uri}
        [(text, metadata)] = ch_client.query(_HEAD, parameters=params).result_rows
        return str(text), dict(json.loads(metadata))

    # An outside sender, by address.
    listed = _erased(base, admin, org, ANA["email"])
    assert {d["source_uri"]: d["source_name"] for d in listed} == {both: NAME, theirs: NAME}
    anas = (SHIP, STAGING, LATER, ANA["name"], ANA["email"])
    for uri in (both, theirs):
        for text in rows(uri):
            assert not [w for w in anas if w in text], (uri, text)
    text, metadata = head(both)
    assert DEMO in text and REPLY in text and metadata[email_thread.MAILBOX_KEY] == shared
    text, _ = head(theirs)
    assert text.count(PLACEHOLDER) == 2, text

    # The mailbox turns out to be Ben's own address: his erasure takes it with his words.
    _person(ch_client, org, shared)
    _erased(base, admin, org, shared)
    text, metadata = head(both)
    assert DEMO not in text and shared not in text and REPLY in text, text
    assert email_thread.MAILBOX_KEY not in metadata, metadata
    text, metadata = head(theirs)
    assert shared not in text and email_thread.MAILBOX_KEY not in metadata, text
