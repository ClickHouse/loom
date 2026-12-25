"""The copies a person erasure leaves outside its reach, on the real schema.

Ana speaks in a meeting of namespace A, and the extractor holds a decision mined from that
meeting, quoting her turn, in A and in other namespaces; an agent's memory written from
the meeting quotes her too, linked `derived_from` it. A meeting she is not in makes each
other namespace one an org-wide preview searches.

The org admin, with no grant on a restricted namespace R, erases Ana under `["*"]`: its
preview leaves R out and says its confirmation reaches what it counts outside, its
confirmation purges R's decision and counts it, and its receipt names the namespaces it
reached in its view, never R. A's admin erases Ana in A: B's decision, and B's memory
derived from A's meeting, stay, counted, recorded and answered on the receipt with the
line on who erases them; B's admin's preview scoped to B lists them, and its confirmation
erases them, whether B's admin took that preview before A's confirmation or after it.
Once judged, no later preview lists them. A's meeting deleted between A's admin's preview
and its confirmation still decides the decision and the memory quoting it, which the
confirmation erases. Ana named by her tracker user id alone: B's decision quoting her
comment on an issue of A, which A's admin's erasure leaves, is listed by a later preview by
that id whose blocks match it (B's admin's where B holds a tracker source, the org admin's
over every namespace where B holds none) and erased by its confirmation.

A defect these fail on: a decision in an unreadable namespace kept by an org admin's
erasure, or named on its receipt; a copy left outside unrecorded, so no later preview
lists it; a later confirmation that judges only the copies its preview listed; a judged
copy listed again; a receipt without its outside count, line or namespaces reached; a
source removed after the preview that no longer decides what quotes it; or a copy left by
an erasure that names the person by upstream ids alone recorded with no hash of them, so
no later preview lists it and no confirmation judges it.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from loom.erasure import speaker_request_from_preview

from server.erasure.domain.scope_sentences import OUTSIDE_LINE
from server.erasure.store import derived_rows
from server.erasure.store.derived_rows import MemoryEdge
from server.knowledge.app import discussion_writes
from server.knowledge.domain.discussion import (
    DiscussionItem,
    ItemMeta,
    Participant,
    Turn,
    TurnMap,
)
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _lineage, _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

pytestmark = pytest.mark.slow

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
ANA_UID = "a0000001-aaaa-4aaa-8aaa-000000000001"  # Ana's tracker user id
# Ana and Ben on the tracker, each an author by user id alone, with no email stored.
TRACKER_PEOPLE = (
    Participant("Ana Ruiz", "", ANA_UID, store_kind="linear"),
    Participant("Ben Ortiz", "", "b0000002-bbbb-4bbb-8bbb-000000000002", store_kind="linear"),
)
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
NOTE = "notes/export-date"  # the key of the memory an agent wrote from Ana's meeting
_ACCOUNT = ["org", "namespace", "owner_email", "contact_email", "password_hash"]
_ACCOUNT += ["classification", "created_at", "updated_at"]


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _preview(
    url: str,
    token: str,
    org: str,
    namespaces: list[str],
    identifiers: dict[str, list[str]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ana's preview over `namespaces`, by her email unless `identifiers` names her: (its
    request, its answer)."""
    ids = identifiers or {"emails": [EMAIL]}
    request = {"org": org, "namespaces": namespaces, "identifiers": ids}
    return request, _post(url, token, "erasure.speaker_preview", request)


def _confirm(
    url: str, token: str, org: str, request: dict[str, Any], answer: dict[str, Any]
) -> dict[str, Any]:
    """The erasure requested from the preview, completed with no residue: its status."""
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-5"
    )
    started = _post(url, token, "erasure.request", {"org": org, **body})
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(
            _post(url, token, "erasure.status", {"org": org, "erasure_id": started["erasure_id"]})
        )
        return status.get("status") in ("completed", "failed", "abandoned")

    wait_until(done, max_wait=420, interval=2, description="the person erasure's end")
    assert (status["status"], status["residue_count"]) == ("completed", 0), status
    return status


def _restricted(ch: Any, org: str, namespace: str) -> None:
    """`namespace` classified restricted, before the server first reads the org's set."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ch.insert(
        "loom.namespaces",
        [[org, namespace, "ops", "", "", "restricted", now, now]],
        column_names=_ACCOUNT,
    )


def _seed(org: str, meeting_in: list[str], decisions_in: list[str]) -> tuple[str, dict[str, str]]:
    """Ana's meeting in the first namespace of `meeting_in` and one without her in each
    other, and a decision mined from Ana's meeting, quoting her turn, in each namespace of
    `decisions_in`: (her meeting's address, namespace -> the decision's key)."""
    home = meeting_in[0]

    async def seed() -> tuple[str, dict[str, str]]:
        planning = ""
        for ns in meeting_in:
            src = _speakers.source(org, ns, "Weekly planning", "recording")
            await sources_store.insert_source(src)
            if ns == home:
                lines = [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)]
                planning = await _speakers.meeting(src, "Planning 2026-11-03", lines, [ANA, BEN])
            else:
                await _speakers.meeting(src, "Standup 2026-11-04", [("Ben Ortiz", DEMO)], [BEN])
        keys: dict[str, str] = {}
        for ns in decisions_in:
            keys[ns], _ = await _speakers.mined(
                org, ns, home, planning, scenario="export date", speaker="Ana Ruiz", words=SHIP,
                turn_id=1,
            )  # fmt: skip
        return planning, keys

    return run(seed)


def _seed_issue(org: str, namespaces: list[str], decisions_in: list[str]) -> dict[str, str]:
    """A tracker source reading issues alone, whose authors it keys by user id, in each
    namespace of `namespaces`; an issue of the first that Ana opens and Ben answers,
    written as the tracker's sync writes it; and a decision mined from that issue, quoting
    Ana's comment, in each namespace of `decisions_in`: namespace -> the decision's key."""
    home = namespaces[0]
    uri = f"https://linear.app/acme/issue/ENG-{uuid.uuid4().int % 10_000}"
    lines = (("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO))
    text, turns = "", []
    for n, (who, words) in enumerate(lines):
        passage, start = f"{who}: {words}", len(text)
        text += passage + "\n\n"
        said = datetime(2026, 11, 3, 14, n, tzinfo=UTC)
        turns.append(Turn(n + 1, who, n, None, None, said, start, start + len(passage), "", None))
    stamp = datetime(2026, 11, 3, 14, tzinfo=UTC)
    issue = TurnMap(
        "chat", "issue_thread", stamp, "turn", None, "", "", TRACKER_PEOPLE, tuple(turns), (), False
    )

    async def seed() -> dict[str, str]:
        for ns in namespaces:
            src = _speakers.source(org, ns, "Tracker", "linear")
            src = replace(src, items=[{"type": "workspace", "include": ["issues"]}])
            await sources_store.insert_source(src)
            if ns == home:
                f = {"id": uri, "name": "Export date", "modifiedTime": stamp.isoformat()}
                meta = ItemMeta(uri, uri, "issue_thread", stamp, "Export date")
                item = DiscussionItem(meta, "Export date", text, issue, {})
                with pipeline_actor(SYNC_WORKER_ACTOR):
                    assert await discussion_writes.write_item(
                        src, f, item, ingested_format="markdown"
                    )
        keys: dict[str, str] = {}
        for ns in decisions_in:
            keys[ns], _ = await _speakers.mined(
                org, ns, home, uri, scenario="export date", speaker="Ana Ruiz", words=SHIP,
                turn_id=1,
            )  # fmt: skip
        return keys

    return run(seed)


def _derived_memory(url: str, token: str, org: str, namespace: str, item: str) -> MemoryEdge:
    """A memory of `namespace` quoting Ana's turn, linked `derived_from` her meeting
    `item`, as an agent that wrote it from the meeting links it: its edge."""
    ident = {"org": org, "namespace": namespace, "agent": "notes"}
    _post(url, token, "memory.set", {**ident, "memory_key": NOTE, "value": f"Ana said: {SHIP}"})
    link = {"from_key": NOTE, "to_key": item, "relation": "derived_from"}
    _post(url, token, "memory.link", {**ident, **link})
    edge = MemoryEdge(namespace, NOTE, item)
    wait_until(
        lambda: edge in run(lambda: derived_rows.memory_edges(org, [item])),
        max_wait=60,
        interval=1,
        description="the derived_from edge",
    )
    return edge


def _memory_gone(org: str, edge: MemoryEdge) -> bool:
    """Whether every row of the memory at the edge is erased: tombstoned or redacted."""

    async def heads() -> list[derived_rows.MemoryHead]:
        await _lineage.projected(org, edge.namespace)
        return await derived_rows.memory_heads(org, [edge])

    return all(h.gone for h in run(heads))


def _decisions(org: str, namespace: str) -> set[str]:
    """The keys of the extractor's decisions the namespace still holds."""
    return set(run(lambda: _lineage.rows(org, namespace)))


def test_an_org_admins_erasure_purges_and_counts_a_decision_it_cannot_read(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, tag = unique_org("speaker-outside-org"), uuid.uuid4().hex[:6]
    a, b, r = f"so-a-{tag}", f"so-b-{tag}", f"so-r-{tag}"
    _restricted(ch_client, org, r)
    _, keys = _seed(org, [a, b, r], [a, r])
    org_admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])

    request, answer = _preview(control_plane_url, org_admin, org, ["*"])
    assert sorted(block["namespace"] for block in answer["namespaces"]) == sorted([a, b])
    # Its confirmation reaches what the preview counts outside, R's decision among them.
    assert answer["decisions_reach"] == "org"
    status = _confirm(control_plane_url, org_admin, org, request, answer)

    assert (status["decisions_purged"], status["decisions_outside_scope"]) == (2, 0), status
    assert _decisions(org, a) == set() and _decisions(org, r) == set()
    assert keys[r] not in str(status)
    # R is reached but hidden from the org admin's view: the receipt never names it.
    assert status["reached_namespaces"] == sorted([a, b])
    assert (status["outside_left"], status["outside_line"]) == (0, OUTSIDE_LINE)


@pytest.mark.parametrize("b_previews_first", [False, True], ids=["b-after", "b-before"])
def test_a_decision_as_admin_leaves_in_b_is_listed_and_erased_by_bs_admin(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    b_previews_first: bool,
) -> None:
    org, tag = unique_org("speaker-outside"), uuid.uuid4().hex[:6]
    a, b = f"so-a-{tag}", f"so-b-{tag}"
    planning, keys = _seed(org, [a, b], [a, b])
    a_admin = mint_test_token(org=org, namespaces=[a], roles=["admin"], subject="ada")
    b_admin = mint_test_token(org=org, namespaces=[b], roles=["admin"], subject="bea")
    url = control_plane_url
    memory = _derived_memory(url, b_admin, org, b, planning)

    if b_previews_first:
        # B's admin previews before anything is recorded: its confirmation, run after A's,
        # judges the rows its reach holds then, not the list it was shown.
        b_request, b_answer = _preview(url, b_admin, org, [b])
        assert (b_answer["outside_rows"], b_answer["outside_rows_more"]) == ([], 0)

    a_request, a_answer = _preview(url, a_admin, org, [a])
    [block] = a_answer["namespaces"]
    assert (block["decisions_outside_scope"], block["derived_outside_scope"]) == (1, 1)
    assert a_answer["decisions_reach"] == "scope"
    a_status = _confirm(url, a_admin, org, a_request, a_answer)
    assert (a_status["decisions_purged"], a_status["decisions_outside_scope"]) == (1, 1)
    assert a_status["derived_outside_scope"] == 1
    assert (a_status["outside_left"], a_status["outside_line"]) == (2, OUTSIDE_LINE)
    assert a_status["reached_namespaces"] == [a]
    assert _decisions(org, a) == set()
    assert _decisions(org, b) == {keys[b]}
    assert not _memory_gone(org, memory)

    if not b_previews_first:
        b_request, b_answer = _preview(url, b_admin, org, [b])
        # In key order: a derived memory's key opens with its kind, a decision's with its
        # namespace.
        assert [
            (r["kind"], r["namespace"], r["key"], r["basis"]) for r in b_answer["outside_rows"]
        ] == [("memory", b, NOTE, "quotes"), ("decision", b, keys[b], "quotes")]
        assert (b_answer["outside_rows_more"], b_answer["outside_line"]) == (0, OUTSIDE_LINE)
    b_status = _confirm(url, b_admin, org, b_request, b_answer)
    assert (b_status["decisions_purged"], b_status["decisions_outside_scope"]) == (1, 0)
    assert (b_status["derived_erased"]["memory"], b_status["derived_outside_scope"]) == (1, 0)
    assert (b_status["outside_left"], b_status["reached_namespaces"]) == (0, [b])
    assert _decisions(org, b) == set()
    assert _memory_gone(org, memory)

    # Judged by B's erasure: no later preview lists it, from either admin.
    for token, ns in ((b_admin, b), (a_admin, a)):
        _, later = _preview(url, token, org, [ns])
        assert (later["outside_rows"], later["outside_rows_more"]) == ([], 0), later


@pytest.mark.parametrize("b_holds_tracker", [True, False], ids=["b-admin", "org-admin"])
def test_a_copy_left_by_an_erasure_naming_the_person_by_a_user_id_alone_is_erased_later(
    control_plane_url: str, mint_test_token: Callable[..., str], b_holds_tracker: bool
) -> None:
    """A's admin erases Ana by her tracker user id alone, with no email or name: the
    decision in B quoting her comment on A's issue stays, recorded with that id's hash.
    Where B holds a tracker source, B's admin's preview by the same id matches it in B,
    lists the copy, and its confirmation erases it. Where B holds none, the org admin's
    preview over every namespace matches it in A, lists the copy, and its confirmation,
    which reaches every namespace, erases it."""
    org, tag = unique_org("speaker-outside-uid"), uuid.uuid4().hex[:6]
    a, b = f"so-a-{tag}", f"so-b-{tag}"
    keys = _seed_issue(org, [a, b] if b_holds_tracker else [a], [a, b])
    a_admin = mint_test_token(org=org, namespaces=[a], roles=["admin"], subject="ada")
    url, by_id = control_plane_url, {"upstream_ids": [f"linear:{ANA_UID}"]}

    a_request, a_answer = _preview(url, a_admin, org, [a], by_id)
    [block] = a_answer["namespaces"]
    assert block["decisions_outside_scope"] == 1, block
    a_status = _confirm(url, a_admin, org, a_request, a_answer)
    assert (a_status["decisions_purged"], a_status["decisions_outside_scope"]) == (1, 1)
    assert a_status["outside_left"] == 1, a_status
    assert _decisions(org, a) == set()
    assert _decisions(org, b) == {keys[b]}

    if b_holds_tracker:
        token = mint_test_token(org=org, namespaces=[b], roles=["admin"], subject="bea")
        reach = [b]
    else:
        token = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
        reach = ["*"]
    request, answer = _preview(url, token, org, reach, by_id)
    assert [(r["kind"], r["namespace"], r["key"], r["basis"]) for r in answer["outside_rows"]] == [
        ("decision", b, keys[b], "quotes")
    ]
    status = _confirm(url, token, org, request, answer)
    assert (status["decisions_purged"], status["outside_left"]) == (1, 0), status
    assert _decisions(org, b) == set()
    _, later = _preview(url, token, org, reach, by_id)
    assert (later["outside_rows"], later["outside_rows_more"]) == ([], 0), later


def test_a_source_deleted_after_the_preview_still_decides_what_quotes_it(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """A's admin previews Ana in A, which lists the decision and the memory quoting her
    meeting; the meeting is deleted before the confirmation, which erases both, judged on
    the person's words the preview recorded and the deleted meeting holds."""
    org, tag = unique_org("speaker-outside-gone"), uuid.uuid4().hex[:6]
    a = f"so-a-{tag}"
    planning, keys = _seed(org, [a], [a])
    # Kept by a person, so the meeting's deletion leaves the decision served.
    run(lambda: _lineage.pin(org, a, keys[a]))
    a_admin = mint_test_token(org=org, namespaces=[a], roles=["admin"], subject="ada")
    url = control_plane_url
    memory = _derived_memory(url, a_admin, org, a, planning)

    request, answer = _preview(url, a_admin, org, [a])
    [block] = answer["namespaces"]
    assert [d["memory_key"] for d in block["decisions_quoting"]] == [keys[a]]
    assert [(r["kind"], r["key"]) for r in block["derived_rows"]] == [("memory", NOTE)]
    run(lambda: _lineage.delete(org, a, planning))
    status = _confirm(url, a_admin, org, request, answer)

    assert (status["decisions_purged"], status["derived_erased"]["memory"]) == (1, 1)
    assert _decisions(org, a) == set()
    assert _memory_gone(org, memory)
