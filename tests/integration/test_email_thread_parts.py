"""A pushed email thread written in parts, against ClickHouse and a running server: a
thread past the message bound, and one whose messages span more than the thread window,
each give a part after the first whose `continues` link to the part before it is in the
link store, and a search for the thread's subject finds every part."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain import email_thread
from server.knowledge.domain.assigned_source import assigned_uri
from tests.integration._eventually import overrides_adopted_sync, wait_until
from tests.integration._required_receipts import operator, store_setting
from tests.integration.test_mail_guard_probes import (
    NAME,
    _assigned,
    _box,
    _claimed,
    _end,
    _evidence,
    _home,
    _next,
)
from tests.integration.test_source_worker_turn_ch import HOME, _post, _upload

MESSAGES_MAX = "knowledge_mail_messages_per_thread_max"
START = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
_LINKS = (
    "SELECT from_address, to_address FROM loom.item_links FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND relation = {relation:String}"
    " AND removed = 0 AND has({uris:Array(String)}, from_address)"
)


@pytest.fixture
def ten_messages_a_part(control_plane_url: str) -> Iterator[None]:
    """The message bound at its least, 10, on every process for the test."""
    store_setting(control_plane_url, MESSAGES_MAX, 10)
    try:
        yield
    finally:
        with operator(control_plane_url) as c:
            c.post("/v1/admin/settings.set", json={"name": MESSAGES_MAX, "clear": True})
        overrides_adopted_sync()


def _record(mailbox: str, subject: str, days: list[int]) -> str:
    """A thread of one message on each of `days` (days after START), each its own words."""
    messages = [
        {
            "message_id": f"<{subject.split()[0].lower()}-{n}@example.com>",
            "subject": subject,
            "sender": {"name": "Ana Ruiz", "email": "ana@example.com"},
            "to": [{"email": mailbox}],
            "sent_at": (START + timedelta(days=day, minutes=n)).isoformat(),
            "body_text": f"Step {n} of the {subject.lower()} is ready for the team to check.",
        }
        for n, day in enumerate(days, 1)
    ]
    return json.dumps({"mailbox": mailbox, "messages": messages})


def _put(base: str, worker: str, org: str, turn: dict[str, Any], doc: str, text: str) -> str:
    at = {"org": org, "namespace": HOME, "name": NAME, "claim": turn["claim"]}
    put = _upload(doc, text, title="", mime_type=email_thread.MEDIA_TYPE)
    answer = _post(base, worker, "knowledge.source.worker.put", {**at, **put})
    assert answer.status_code == 200, answer.text[:400]
    assert answer.json()["status"] == "stored", answer.text[:400]
    return str(answer.json()["source_uri"])


def _links(ch_client: Any, org: str, uris: list[str]) -> set[tuple[str, str]]:
    params = {"org": org, "ns": HOME, "relation": email_thread.CONTINUES, "uris": uris}
    return {(a, b) for a, b in ch_client.query(_LINKS, parameters=params).result_rows}


def _found(base: str, reader: str, org: str, query: str) -> set[str]:
    body = {"org": org, "namespace": HOME, "query": query, "top_k": 10}
    answer = _post(base, reader, "knowledge.search", body)
    assert answer.status_code == 200, answer.text[:400]
    return {hit["source_uri"] for hit in answer.json()["results"]}


@pytest.mark.usefixtures("ten_messages_a_part")
def test_each_part_continues_the_one_before_and_is_found_by_the_subject(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
) -> None:
    """Fails when a thread past the message bound or past the thread window is not cut
    into parts, a part's `continues` link to the part before it is missing from the link
    store or points elsewhere, or a search for the subject misses a part."""
    base = control_plane_url
    org, host, worker, writer = _home(base, mint_test_token, ch_client, worker_source_org, "mp")
    shared = _box("help")
    _assigned(base, host, org, shared)
    # An assigned source's records link once an admin sets its profile.
    trust = [{"id": "rows", "rule": "entry", "field": "links"}]
    at = {"org": org, "namespace": HOME, "name": NAME}
    linked = _post(base, host, "knowledge.source.update", {**at, "profile": {"trust": trust}})
    assert linked.status_code == 200, linked.text[:400]
    _end(base, worker, org, _claimed(base, worker, org), mailbox_evidence=[_evidence(shared)])
    turn = _next(base, worker, writer, org)
    source_id = turn["source"]["source_id"]

    # 25 messages under a bound of 10 a part; then two weeks and six weeks apart, past
    # the default 30-day window from the part's first message.
    threads = {
        "conv-long": ("Quillfeather rollout", [0] * 25, 3),
        "conv-slow": ("Lanternwick migration", [0, 14, 42], 2),
    }
    reader = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    for doc, (subject, days, parts) in threads.items():
        first = _put(base, worker, org, turn, doc, _record(shared, subject, days))
        uris = [assigned_uri(source_id, email_thread.part_id(doc, n)) for n in range(parts)]
        assert first == uris[0]
        expected = {(uris[n], uris[n - 1]) for n in range(1, parts)}
        wait_until(
            lambda uris=uris, expected=expected: _links(ch_client, org, uris) == expected,
            max_wait=60,
            interval=1,
            description=f"the continues links of {doc}",
        )
        assert set(uris) <= _found(base, reader, org, subject), doc
    _end(base, worker, org, turn)
