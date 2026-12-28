"""A person erasure's per-item row end to end, in this process over HTTP on a server that
requires a token (`per_item_world`).

The shadow row `roadmap` of `eng~derived` carries the copy `P`, whose list names x and l,
and quotes Ana's words in a planning call of `eng` that a `derived_from` edge names as its
source. x and r administer `eng` and `r1`, the label's namespace; `P`'s list leaves r out.
Previewing Ana, x sees the row listed with its basis and path. r, an org admin and a
platform admin see it in no field of a block, and r's block reads the same as before the
edge existed; the platform admin alone reads it on `P`'s mirror line, and a viewer gets no
preview. r's person export serves the same derived sections with and without the row,
x's serves it once. r's confirmation erases it and its census finds nothing left: the
receipt counts it in no derived figure for r or the org admin and on `P`'s mirror
line for the platform admin. The viewer l reads the row before erasure but gets no
receipt from `erasure.status` or `erasure.list`.

A row can also be built only from one of Ana's copies behind the mirror line: a planning
call a mirrored recording source of `eng` keeps in `P`'s mirror, its list naming x, which
the row's label carries in place of `P` and no `derived_from` edge names. The preview
judges it on the copy as on a listed item: x sees it listed, r, the org admin and the
platform admin in no field of a block, the platform admin on `P`'s line, and r's block
reads as before. x's person export serves it once, as the copy's list admits x, and
none when x asks for no per-item row; r's serves the same derived sections as before. r's
confirmation that leaves the line keeps the row; one that includes it erases the row,
counted on the line for the platform admin alone. While a replica runs a build before the
one that erases such copies, a confirmation of a preview that recorded one is refused
503 `rollout_incomplete`, with or without a row built from it.

A defect these fail on: a per-item row the requester's lists do not admit listed or
counted in a preview block, an export or a receipt figure, a mirror line's figure
answered to anyone but a platform admin, a hidden row the confirmation leaves, a row built
only from one of the person's copies kept by a confirmation that includes its line or
erased by one that leaves it, served to a requester the copy's list does not admit or
who asks for no per-item row, or a confirmation accepted while a replica would keep it.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from loom.erasure import speaker_request_from_preview

from server.core import instances
from server.core.label_scope import ItemRef
from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.knowledge.store import mirrors
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._eventually import eventually
from tests.integration.per_item_world import (  # noqa: F401 — fixture reuse
    AGENT,
    ENG,
    R1,
    ROWS,
    PerItemWorld,
    email,
    grant_people,
    labelled_reads,
    per_item,
    served,
)

pytestmark = pytest.mark.asyncio

ANA = Participant("Ana Ruiz", "ana.ruiz@example.com", "zoom-ana")
BEN = Participant("Ben Ortiz", "ben.ortiz@example.com", "zoom-ben")
KEY = "roadmap"  # the shadow row the planning call's words reach
PREVIEW = {"namespaces": [ENG], "identifiers": {"emails": [ANA.email]}}
REQUESTER = "ops@example.com"
DERIVED_SECTIONS = ("derived_rows", "decisions", "added_rows")
NO_ROWS = {"document": 0, "memory": 0, "shadow": 0}
# Who probes each surface, beside x, who administers `eng` and is on `P`'s list.
HIDDEN_FROM = ("r-admin", "org-admin", "platform")


async def _admins(w: PerItemWorld, mint: Callable[..., str]) -> None:
    """x and r as admins of `eng` and `r1`, an org admin and a platform admin."""
    person = {"roles": ["admin"], "is_service_account": False, "first_party": True}
    admins = ("x", "r")
    await grant_people(w.store, w.org, admins, role="admin", version=2)
    for who in admins:
        w.tokens[f"{who}-admin"] = mint(
            org=w.org,
            namespaces=[ENG, R1],
            subject=who,
            session_id=f"s-{uuid.uuid4().hex[:8]}",
            **person,
        )
    w.tokens["org-admin"] = mint(org=w.org, namespaces=["*"], roles=["org_admin"], subject="sa:org")
    w.tokens["platform"] = mint(
        org=w.org, namespaces=["*"], roles=["platform_admin"], subject="sa:platform"
    )


async def _planning(w: PerItemWorld) -> str:
    """A planning call of `eng` in which Ana says the row's words; its address."""
    weekly = _speakers.source(w.org, ENG, "Weekly planning", "recording")
    await sources_store.insert_source(weekly)
    lines = [("Ana Ruiz", ROWS[KEY]), ("Ben Ortiz", "Then the demo moves to Monday morning.")]
    return await _speakers.meeting(weekly, "Planning 2026-11-03", lines, [ANA, BEN])


async def _mirrored_planning(w: PerItemWorld) -> ItemRef:
    """A planning call in which Ana says the row's words, kept in `P`'s mirror by a
    mirrored recording source of `eng` under a list naming x; the copy."""
    weekly = dataclasses.replace(
        _speakers.source(w.org, ENG, "Mirrored planning", "recording"),
        access=MIRRORED_ACCESS,
        mirror=w.p.mirror,
    )
    await sources_store.insert_source(weekly)
    lines = [("Ana Ruiz", ROWS[KEY]), ("Ben Ortiz", "Then the demo moves to Monday morning.")]
    started_at = datetime.now(UTC)
    uri = await _speakers.meeting(
        weekly,
        "Planning 2026-11-03",
        lines,
        [ANA, BEN],
        permissions=AccessList(emails=(email("x"),)),
    )
    await mirrors.record_listing(w.org, w.p.mirror, weekly.source_id, weekly.name, started_at)
    return ItemRef(w.p.mirror, uri)


async def _preview(w: PerItemWorld, who: str) -> dict[str, Any]:
    return await w.ok(who, "erasure.speaker_preview", {**PREVIEW, "include_per_item": True})


def _block(answer: dict[str, Any]) -> dict[str, Any]:
    [block] = answer["namespaces"]
    return block


def _shown(answer: dict[str, Any]) -> tuple[Any, ...]:
    """What a block answers of its derived rows and its mirror lines."""
    b = _block(answer)
    return (b["derived_rows"], b["derived_more"], b["derived_outside_scope"], b["mirrors"])


def _request(answer: dict[str, Any], **options: Any) -> dict[str, Any]:
    return speaker_request_from_preview(
        {"request": PREVIEW, "answer": answer}, requester=REQUESTER, **options
    )


async def _derived_sections(w: PerItemWorld, who: str, answer: dict[str, Any], **asked: Any) -> Any:
    """`who`'s person export of the preview `answer`, with `asked` (`include_per_item`):
    its derived sections and their counts."""
    body = _request(answer)
    sent = {k: body[k] for k in ("scope_type", "scope_value", "requester")}
    sent.update({"include_per_item": True, **asked})
    exported = await w.ok(who, "erasure.export", sent)
    counts = {s: exported["counts"].get(s) for s in DERIVED_SECTIONS}
    return {s: exported[s] for s in DERIVED_SECTIONS}, counts


async def _receipts(w: PerItemWorld, who: str, erasure_id: str) -> tuple[Any, Any]:
    """The erasure's status and list row as `who` reads them (None for one not
    answered)."""
    headers = {"Authorization": f"Bearer {w.tokens[who]}"}
    got = await w.http.post(
        "/v1/erasure.status", json={"org": w.org, "erasure_id": erasure_id}, headers=headers
    )
    listed = await w.http.post("/v1/erasure.list", json={"org": w.org}, headers=headers)
    assert got.status_code == 200 and listed.status_code == 200, (who, got.text, listed.text)
    status = got.json() if got.json().get("found") else None
    rows = [r for r in listed.json()["rows"] if r["erasure_id"] == erasure_id]
    return status, rows[0] if rows else None


async def test_a_per_item_row_shows_only_to_a_requester_its_list_admits(
    per_item: PerItemWorld,  # noqa: F811
    mint_test_token: Callable[..., str],
) -> None:
    w = per_item
    await _admins(w, mint_test_token)
    planning = await _planning(w)
    before = await _preview(w, "r-admin")
    exported_before = await _derived_sections(w, "r-admin", before)

    link = {"namespace": ENG, "from_key": KEY, "to_key": planning, "relation": "derived_from"}
    await w.ok("w", "memory.link", link)

    # The preview: listed for x alone, the line's figure for the platform admin alone.
    answers = {who: await _preview(w, who) for who in ("x-admin", *HIDDEN_FROM)}
    listed = _block(answers["x-admin"])["derived_rows"]
    assert [(r["kind"], r["namespace"], r["key"], r["basis"], r["path"]) for r in listed] == [
        ("shadow", ENG, KEY, "quotes", f"derived_from {planning}")
    ]
    assert _shown(answers["r-admin"]) == _shown(before)
    for who in HIDDEN_FROM:
        derived_rows, more, outside, mirrors = _shown(answers[who])
        assert (derived_rows, more, outside) == ([], 0, 0), who
        figure = 1 if who == "platform" else None
        assert [(m["code"], m["derived"]) for m in mirrors] == [(w.p.mirror, figure)], who
    viewer = await w.http.post(
        "/v1/erasure.speaker_preview",
        json={"org": w.org, **PREVIEW, "include_per_item": True},
        headers={"Authorization": f"Bearer {w.tokens['l']}"},
    )
    assert viewer.status_code == 403 and KEY not in viewer.text, viewer.text[:500]

    # The export: the same derived sections for r with and without the row, the row once
    # for x.
    assert await _derived_sections(w, "r-admin", answers["r-admin"]) == exported_before
    sections, counts = await _derived_sections(w, "x-admin", answers["x-admin"])
    assert [(r["namespace"], r["key"]) for r in sections["derived_rows"]["rows"]] == [(ENG, KEY)]
    assert counts["derived_rows"] == 1

    # r's confirmation erases the row x could read, and its census finds nothing left.
    body = {"agent": AGENT, "namespace": ENG, "memory_key": KEY, "include_per_item": True}
    assert (await w.ok("x", "memory.get", body))["found"]
    assert (await w.ok("l", "memory.get", body))["found"]
    started = await w.ok("r-admin", "erasure.request", _request(answers["r-admin"]))
    erasure_id = started["erasure_id"]

    async def ended() -> dict[str, Any]:
        status = await w.ok("r-admin", "erasure.status", {"erasure_id": erasure_id})
        return status if status.get("status") in ("completed", "failed", "abandoned") else {}

    status = await eventually(ended, max_wait=420, interval=1, description="the erasure's end")
    assert status["status"] == "completed" and status["residue_count"] == 0, status
    assert not (await w.ok("x", "memory.get", body))["found"]

    # The receipt: the line the request included, its figure for the platform admin
    # alone, and no derived figure. A list row answers the line to the platform admin only.
    assert await _receipts(w, "l", erasure_id) == (None, None)
    for who in ("r-admin", "org-admin", "platform"):
        status, row = await _receipts(w, who, erasure_id)
        platform = who == "platform"
        line = (w.p.mirror, "include", 1 if platform else None)
        for answered, lines in ((status, [line]), (row, [line] if platform else None)):
            assert answered is not None, (who, "an admin reads the receipt")
            got = answered.get("mirror_lines")
            shown = got and [(m["code"], m["choice"], m.get("derived")) for m in got]
            assert shown == lines, (who, answered)
            assert answered["derived_erased"] == NO_ROWS, (who, answered)
            assert answered["derived_outside_scope"] == 0, (who, answered)


async def _confirmed(w: PerItemWorld, who: str, body: dict[str, Any]) -> str:
    """`who`'s confirmation of `body`, once it completed; its id."""
    started = await w.ok(who, "erasure.request", body)
    erasure_id = started["erasure_id"]

    async def ended() -> dict[str, Any]:
        status = await w.ok(who, "erasure.status", {"erasure_id": erasure_id})
        return status if status.get("status") in ("completed", "failed", "abandoned") else {}

    status = await eventually(ended, max_wait=420, interval=1, description="the erasure's end")
    assert status["status"] == "completed" and status["residue_count"] == 0, status
    return str(erasure_id)


async def test_a_row_built_only_from_a_persons_copy_goes_with_its_line(
    per_item: PerItemWorld,  # noqa: F811
    mint_test_token: Callable[..., str],
) -> None:
    w = per_item
    await _admins(w, mint_test_token)
    copy = await _mirrored_planning(w)
    before = await _preview(w, "r-admin")
    exported_before = await _derived_sections(w, "r-admin", before)
    await w.carry([copy])

    # The preview: listed for x, whom the copy's list admits; hidden from everyone else,
    # on the line's figure for the platform admin alone.
    answers = {who: await _preview(w, who) for who in ("x-admin", *HIDDEN_FROM)}
    listed = _block(answers["x-admin"])["derived_rows"]
    assert [(r["kind"], r["namespace"], r["key"], r["basis"], r["path"]) for r in listed] == [
        ("shadow", ENG, KEY, "quotes", "derived_from")
    ]
    assert _shown(answers["r-admin"]) == _shown(before)
    for who in HIDDEN_FROM:
        derived_rows, more, outside, mirrors = _shown(answers[who])
        assert (derived_rows, more, outside) == ([], 0, 0), who
        figure = 1 if who == "platform" else None
        assert [(m["code"], m["derived"]) for m in mirrors] == [(w.p.mirror, figure)], who

    # The export: the row once for x, none when x asks for no per-item row, and nothing
    # new for r.
    assert await _derived_sections(w, "r-admin", answers["r-admin"]) == exported_before
    sections, counts = await _derived_sections(w, "x-admin", answers["x-admin"])
    rows = sections["derived_rows"]["rows"]
    assert [(r["namespace"], r["key"], r["basis"], r["path"]) for r in rows] == [
        (ENG, KEY, "quotes", "derived_from")
    ]
    assert counts["derived_rows"] == 1
    sections, counts = await _derived_sections(
        w, "x-admin", answers["x-admin"], include_per_item=False
    )
    assert sections["derived_rows"]["rows"] == [] and counts["derived_rows"] == 0

    # r's confirmation that leaves the line keeps the copy's row.
    body = {"agent": AGENT, "namespace": ENG, "memory_key": KEY, "include_per_item": True}
    left = _request(answers["r-admin"], leave_mirrors=[w.p.mirror])
    await _confirmed(w, "r-admin", left)
    assert (await w.ok("x", "memory.get", body))["found"]

    # One that includes it erases the copy and the row, counted on the line alone.
    erasure_id = await _confirmed(w, "r-admin", _request(await _preview(w, "r-admin")))
    assert not (await w.ok("x", "memory.get", body))["found"]
    for who in ("r-admin", "platform"):
        status, _row = await _receipts(w, who, erasure_id)
        assert status is not None, who
        lines = [(m["code"], m["choice"], m.get("derived")) for m in status["mirror_lines"]]
        assert lines == [(w.p.mirror, "include", 1 if who == "platform" else None)], who
        assert status["derived_erased"] == NO_ROWS, (who, status)


@pytest.mark.parametrize("carried", [False, True])
async def test_a_confirmation_of_a_preview_that_recorded_a_copy_waits_for_the_rollout(
    per_item: PerItemWorld,  # noqa: F811
    mint_test_token: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
    carried: bool,
) -> None:
    """The preview records Ana's copy behind the line, with no row built from it or with
    one. While a replica runs a build before PERSON_PER_ITEM_MIGRATION, which would leave
    the copy as no source of a row built from it, the confirmation is refused, nothing
    erased."""
    w = per_item
    await _admins(w, mint_test_token)
    copy = await _mirrored_planning(w)
    if carried:
        await w.carry([copy])
    answer = await _preview(w, "r-admin")

    async def behind(ch: Any, migration: int) -> bool | None:
        return migration < PERSON_PER_ITEM_MIGRATION

    monkeypatch.setattr(instances, "fleet_state", behind)
    instances._fleet.clear()
    sent = {"Authorization": f"Bearer {w.tokens['r-admin']}"}
    got = await w.http.post(
        "/v1/erasure.request", json={"org": w.org, **_request(answer)}, headers=sent
    )
    assert got.status_code == 503, got.text[:400]
    assert "rollout_incomplete" in got.text, got.text[:400]
    listed = await w.ok("r-admin", "erasure.list", {})
    assert listed["rows"] == []
