"""The mining worker over the email threads a mail source keeps, on the test's own
ClickHouse through the real HTTP transport in this process: a thread a mapped, a table or
a push source sends is mined as an email, and a thread waits its source's quiet period
after its last message, then is mined once that silence has passed."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

import httpx
import pytest

from server.knowledge.domain import email_thread
from tests.fixtures.mining_sources import (
    DIGEST,
    NAME,
    READERS,
    WORKER,
    decision_sources,
    digest_of,
    mine,
    mining_rows,
    post,
    switch,
)
from tests.integration._resources import grant_row, grant_rows, seed_namespaces, unique_org
from tests.integration.test_decision_mining_engines_ch import quiet as quiet  # the fixture
from tests.integration.test_decision_mining_engines_ch import served as served  # the fixture

pytestmark = pytest.mark.usefixtures("ch_target_required")

HOME = "fleet-scout"
ADMIN = "uma.ortiz@example.com"
BEN = {"name": "Ben Ode", "email": "ben.ode@example.com"}
ANA = {"name": "Ana Ruiz", "email": "ana.ruiz@example.com"}
# The contract the worker's spec declares: terms that keep copies and outside bodies.
CONTRACT = {"terms": {"storage": "allowed", "outside_bodies": "allow"}}
# A heading in the first message opens a part of the thread the model reads as its own.
SAID = [
    (
        "2026-02-01T09:00:00+00:00",
        "## Export\n\nWe keep the nightly export in Parquet. Readers load it in one pass.",
    ),
    ("2026-02-01T10:00:00+00:00", "Compaction runs after the export."),
]


def _mailbox() -> str:
    """A shared mailbox no other test names: the person stores the guard reads are shared
    by every test of the cell."""
    return f"exports.{uuid.uuid4().hex[:8]}@example.com"


async def _mail_source(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    org: str,
    reader: str,
    mailbox: str,
) -> tuple[str, str]:
    """`HOME`, the worker subject's home, holding a mail source of `reader` named `NAME`
    that reads `mailbox` and is read by every reader of the namespace, confirmed by its
    preview, its mining on: the token of a namespace admin, and the worker's."""
    from server.core.ch import get_client

    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": HOME, "owner_email": WORKER, "tags": ["machine:fleet"]}],
    )
    await grant_rows(get_client(), [grant_row(org, HOME, WORKER, "admin")])
    # Only a person's token acknowledges who reads a source.
    person = {"subject": ADMIN, "is_service_account": False}
    admin = str(mint_test_token(org=org, namespaces=[HOME], roles=["admin"], **person))
    body = {
        "org": org,
        "namespace": HOME,
        "name": NAME,
        "worker_subject": WORKER,
        "reader": reader,
        "ref": f"{NAME}-1",
        "generation": 1,
        "profile_digest": DIGEST,
        **READERS[reader],
        "shape": "email_thread",
        "mailboxes": [mailbox],
        "access": "namespace",
        "upstream_rights": "per_item",
    }
    preview = await post(served, admin, "knowledge.source.worker_assign_preview", body)
    assert preview.status_code == 200, preview.text[:300]
    sha = preview.json()["preview_sha256"]
    made = await post(
        served,
        admin,
        "knowledge.source.worker_assign",
        # The acknowledgement of who reads the mail: a source without it stores nothing.
        {**body, "preview_sha256": sha, "collection_wide_ack": preview.json()["ack_hash"]},
    )
    assert made.status_code == 200, made.text[:300]
    assert (await switch(served, admin, org, HOME, True)).status_code == 200
    worker = str(mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER))
    return admin, worker


async def _turn(
    served: httpx.AsyncClient,
    worker: str,
    org: str,
    reader: str,
    puts: Sequence[dict[str, Any]] = (),
    **report: Any,
) -> list[dict[str, Any]]:
    """One turn of the worker on the source, which a writer asks for: a claim, each put of
    `puts`, and a last commit carrying `report`; each put's answer."""
    named = {"org": org, "namespace": HOME, "name": NAME}
    asked = await post(served, worker, "knowledge.source.sync_now", named)
    assert asked.status_code == 200, asked.text[:300]
    poll = {"org": org, "readers": [reader], "profile_digests": [digest_of(reader)]}
    claimed = await post(served, worker, "knowledge.source.worker.claim", poll)
    assert claimed.status_code == 200, claimed.text[:300]
    assert claimed.json()["status"] == "claimed", claimed.text[:300]
    at = {**named, "claim": claimed.json()["claim"]}
    answers = []
    for body in puts:
        put = await post(served, worker, "knowledge.source.worker.put", {**at, **body})
        assert put.status_code == 200, put.text[:300]
        answers.append(put.json())
    last = {"seq": 1, "done": True, **report}
    ended = await post(served, worker, "knowledge.source.worker.commit", {**at, **last})
    assert ended.status_code == 200, ended.text[:300]
    return answers


def _thread(mailbox: str, document_id: str, said: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """A put of an email thread's record read from `mailbox`: Ana's question, then each
    message of `said` (when, as an ISO time; what was said) by Ben, a reply to the one
    before."""
    ids = [f"<{document_id}-{n}@example.com>" for n in range(len(said))]
    messages = [
        {
            "message_id": ids[n],
            "in_reply_to": ids[n - 1] if n else "",
            "subject": "Export format" if n == 0 else "Re: Export format",
            "sender": BEN,
            "to": [{"name": "Exports", "email": mailbox}, ANA],
            "sent_at": at,
            "body_text": text,
        }
        for n, (at, text) in enumerate(said)
    ]
    text = json.dumps({"mailbox": mailbox, "conversation_id": document_id, "messages": messages})
    return {
        "document_id": document_id,
        "revision": "r1",
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "title": "",
        "mime_type": email_thread.MEDIA_TYPE,
        "payload": text,
    }


async def _kept_thread(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    org: str,
    reader: str,
    said: Sequence[tuple[str, str]],
) -> tuple[str, str]:
    """A mail source of `reader` whose mailbox the guard admitted at its first turn, and the
    thread of `said` its second turn kept: the namespace admin's token and the thread's
    address. The first turn stores the worker's contract, whose terms let the source keep
    an outside sender's body: a deployment that verifies no domain reads every sender as
    outside."""
    mailbox = _mailbox()
    admin, worker = await _mail_source(served, mint_test_token, ch_client, org, reader, mailbox)
    evidence = [{"address": mailbox, "type": "shared", "credential_scope": "mailboxes"}]
    await _turn(served, worker, org, reader, mailbox_evidence=evidence, contract=CONTRACT)
    [put] = await _turn(served, worker, org, reader, [_thread(mailbox, "conv-1", said)])
    assert put["status"] == "stored", put
    return admin, str(put["source_uri"])


@pytest.fixture
def widened(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every live server tells an email thread's origin from a chat's."""
    from server.memory.app import decision_gates

    async def ready() -> bool:
        return True

    monkeypatch.setattr(decision_gates, "versions_ready", ready)


@pytest.mark.parametrize("reader", ["http_mapped", "table", "push"])
async def test_a_mail_thread_of_each_engine_is_mined_as_an_email(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    widened: None,
    quiet: Any,
    reader: str,
) -> None:
    """Fails when an email thread a mapped, table or push mail source keeps is not mined,
    or its row or its decisions are not of origin `email`."""
    org = worker_source_org(unique_org(f"mail-mine-{reader.replace('_', '-')}"))
    _, uri = await _kept_thread(served, mint_test_token, ch_client, org, reader, SAID)
    mined = await mine(org)
    assert (mined.mined, mined.failed, mined.errors) == (1, 0, [])
    assert mining_rows(ch_client, org) == {uri: ("mined", "", "email")}
    found = decision_sources(ch_client, org, HOME)
    assert found and {d["origin"] for d in found} == {"email"}


async def test_a_mail_thread_waits_its_sources_quiet_period_after_its_last_message(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
    widened: None,
    quiet: Any,
) -> None:
    """Fails when a mail thread whose last message is younger than its source's quiet
    period is mined, or is not mined once that period of silence has passed."""
    from server.core.datetimes import as_aware_utc, utc_now
    from server.knowledge.app import decision_mining

    org = worker_source_org(unique_org("mail-mine-quiet"))
    now = utc_now().replace(microsecond=0)
    recent = [
        ((now - timedelta(hours=2)).isoformat(), SAID[0][1]),
        ((now - timedelta(minutes=10)).isoformat(), SAID[1][1]),
    ]
    admin, uri = await _kept_thread(served, mint_test_token, ch_client, org, "table", recent)
    quieted = await post(
        served,
        admin,
        "knowledge.source.update",
        {"org": org, "namespace": HOME, "name": NAME, "mining": {"quiet_period_s": 3_600}},
    )
    assert quieted.status_code == 200, quieted.text[:300]
    first = await mine(org)
    assert first.mined == 0, first
    assert mining_rows(ch_client, org) == {uri: ("pending", "", "email")}
    [ripe] = ch_client.query(
        "SELECT ripe_at FROM loom.decision_mining FINAL WHERE org = {org:String} "
        "AND source_uri = {uri:String}",
        parameters={"org": org, "uri": uri},
    ).result_rows[0]
    assert now < as_aware_utc(ripe) <= now + timedelta(hours=1)
    monkeypatch.setattr(decision_mining, "utc_now", lambda: now + timedelta(hours=1))
    assert (await mine(org)).mined == 1
    assert mining_rows(ch_client, org)[uri] == ("mined", "", "email")
