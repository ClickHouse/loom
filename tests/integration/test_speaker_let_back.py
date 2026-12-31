"""Letting one document a person erasure keeps out whole back in, on the real schema.

An entry of a namespace keeps four synced pages out whole and the person's turns out of
every later meeting, as an erasure that erased the pages leaves it, and holds a fifth
page for the person's words alone; a second entry, limited to its erasure's added rows,
also holds the third page, and the list says what it keeps out. Each page's next sync is
kept out, and Check a link answers it `excluded` for the person with its holders. The
namespace admin lets the first page back by its link typed with a query, as the
words-kept-out list sends it, and the second by the address Check a link answered: each
is stored at its next sync, the list counts two documents fewer, and a meeting written
after still stores none of the person's turns. The third page, let back by the first
entry, stays out while the second entry holds it, and Check a link then names that entry
alone. The fourth page's other link also names a stored copy at another address: that
link is refused naming both addresses, and the held page's own address lets it back. The
entry id as the confirmation, and the page the entry holds for the person's words alone,
are refused and remove nothing. No let-back wrote the entries' table outside the
governance journal (`ops.health`'s `governance_journal_bypass`).

A table source assigned to a worker stores each row with its link column. An entry keeps
one row, which names the person, out whole, as an erasure that purged the row leaves it.
While the revision of the source's spec that declares the rows' link pattern has
qualified but waits for its approval, the row's link names nothing and a let-back by it
is refused, removing nothing; once a namespace admin approved it, Check a link answers
the link `excluded` for the person and the row's sync is kept out, and that link lets
the row back: its next sync stores it, and a meeting written after still stores none of
the person's turns.

Entries are written in this process with `speaker_suppressions.insert_entry`, as an
erasure that erased the pages or the row whole writes them, for documents Loom does not
store; the pages and the meeting are written in-process as their sources' syncs write
them, and the table's rows by the worker's turns.

A defect these fail on: a link resolved to another address than the one the entry hashed,
a let-back after which the next sync is still kept out, one that lets the person's turns
back or ends the entry, a document let back past another entry that still holds it, a
link with two copies let back by either, a list that counts a stored document as kept
out or drops the limited line, a refused request that writes, and an entry version
written past `governed_write`.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import httpx

from server.erasure.app import speaker_entries
from server.erasure.domain.keep_out import LIMITED_LINE, Identifiers, form_sha256
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import speaker_suppressions
from server.knowledge.app import source_sync
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.assigned_source import TABLE_READER, assigned_uri
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _speakers
from tests.integration._in_process import run
from tests.integration._resources import unique_org
from tests.integration._sources import NAME, seed_source
from tests.integration.test_source_qualification import _ended
from tests.integration.test_source_revision import (
    _ASSIGN,
    PASSED,
    PATTERN,
    REVISION,
    _assignment,
    _qualified,
)
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    _assigned,
    _upload,
    qualify_revision,
)

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
# Each page names the person, so an entry that erased it whole keeps every sync of it out.
PAGE = f"Budget review\nowner: {EMAIL}\nreply: thanks, noted"
# A copy of a page stored at another address, which names nobody.
COPY = "Budget review\nreply: thanks, noted"
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
# A table row's text, which names the person, so the entry keeps each sync of it out until
# its address is let back.
ROW = f"Row 8: travel budget, owner {EMAIL}"
_LIVE = (
    "SELECT content FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
    " AND superseded_at IS NULL"
)


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _page() -> str:
    """A page's address as the Drive source stores it: its Docs link."""
    return f"https://docs.google.com/document/d/1{uuid.uuid4().hex[:20]}/edit"


async def _entry(
    org: str, ns: str, *, added: Sequence[str], units: Sequence[str] = (), limited: bool = False
) -> str:
    """An active entry of one erasure of Ana in `ns`, as an erasure that erased the pages
    at `added` whole, and her words in the pages at `units`, writes it (`limited`: one
    whose erasure's preview did not search `ns`); its id."""
    erasure_id = str(uuid.uuid4())
    entry_id = speaker_entries.entry_id_of(erasure_id, ns)
    await speaker_suppressions.insert_entry(
        org,
        ns,
        entry_id=entry_id,
        erasure_id=erasure_id,
        reference="T-9",
        emails=[person_hash(org, "email", EMAIL)],
        slack_ids=[],
        names=[person_hash(org, "name", ANA.name)],
        title_tokens=[],
        retitled=[],
        kept_titles=[],
        selected={},
        decision_reach=[ns],
        include_naming_decisions=False,
        retitle_later=False,
        counts={"emails": 1, "slack_user_ids": 0, "speaker_names": 1},
        added=[address_sha256(a) for a in added],
        forms=form_sha256(org, Identifiers(emails=[EMAIL]), [ANA.name]),
        units=[address_sha256(a) for a in units],
        limited=limited,
    )
    return entry_id


async def _sync(org: str, ns: str, uri: str, *, link: str = "", content: str = PAGE) -> bool:
    """The page's next sync at `uri`, as the Drive source's turn writes it, its link `uri`
    unless `link` gives another: whether it was stored."""
    src = await sources_store.get_source(org, ns, NAME)
    assert src is not None
    at = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    item = {
        "id": uri.split("/")[-2],
        "name": "Budget review",
        "modifiedTime": at.isoformat(),
        "webViewLink": link or uri,
    }
    with pipeline_actor(SYNC_WORKER_ACTOR):
        written = await source_sync.write_document(
            src, item, uri, content, ingested_format="markdown", source_date=at.isoformat()
        )
    return bool(written)


def _stored(ch_client: Any, org: str, ns: str, uri: str) -> bool:
    """Whether `ns` stores a live copy of the document at `uri`."""
    params = {"org": org, "ns": ns, "uri": uri}
    return bool(ch_client.query(_LIVE, parameters=params).result_rows)


def _bypassed(url: str, token: str, org: str) -> list[dict[str, Any]]:
    """The server's writes of the entries' table outside the governance journal, as the
    `ops.health` check lists them to an org admin with the platform role."""
    checks = _post(url, token, "ops.health", {"org": org})["checks"]
    [check] = [c for c in checks if c["name"] == "governance_journal_bypass"]
    return [s for s in check["data"]["sites"] if s["table"] == speaker_suppressions.TABLE]


def _later_meeting_keeps_the_turns_out(
    url: str, mint_test_token: Callable[..., str], ch_client: Any, org: str, ns: str
) -> None:
    """The entries still keep the person's turns out of a meeting written after the
    let-backs, and no let-back wrote the entries' table outside the governance journal."""
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def written() -> str:
        await sources_store.insert_source(weekly)
        lines = [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)]
        return await _speakers.meeting(weekly, "Weekly planning 2026-12-08", lines, [ANA, BEN])

    params = {"org": org, "ns": ns, "uri": run(written)}
    [(text,)] = ch_client.query(_LIVE, parameters=params).result_rows
    assert SHIP not in text and DEMO in text and PLACEHOLDER in text, text
    operator = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "platform_admin"])
    assert _bypassed(url, operator, org) == []


def test_one_document_let_back_is_stored_at_its_next_sync_and_the_persons_turns_stay_out(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    url = control_plane_url
    org, ns = unique_org("let-back"), f"eng-{uuid.uuid4().hex[:8]}"
    seed_source(ch_client, org, ns)
    typed, checked, shared, units, held = (_page() for _ in range(5))
    # The held page's other link, which a copy stored at its own address also stores.
    view = held.removesuffix("/edit") + "/view"
    copy = f"https://wiki.example.com/{uuid.uuid4().hex[:12]}/budget-review"

    async def seed() -> tuple[str, str]:
        mine = await _entry(org, ns, added=[typed, checked, shared, held], units=[units])
        return mine, await _entry(org, ns, added=[shared], limited=True)

    mine, other = run(seed)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    scope = {"org": org, "namespace": ns}

    def listed() -> dict[str, dict[str, Any]]:
        answer = _post(url, admin, "erasure.suppressions_list", scope)
        return {e["entry_id"]: e for e in answer["entries"]}

    def held_out() -> dict[str, int]:
        return {e: entry["documents_held_out"] for e, entry in listed().items()}

    def located(entry: str) -> dict[str, Any]:
        answer = _post(url, admin, "knowledge.source.locate", {**scope, "entries": [entry]})
        [match] = answer["entries"][0]["matches"]
        return match

    def let_back(entry_id: str, address: str, confirm: str | None = None) -> httpx.Response:
        body = {**scope, "entry_id": entry_id, "address": address}
        return _call(
            url, admin, "erasure.suppressions_remove", {**body, "confirm": confirm or address}
        )

    for uri in (typed, checked, shared, held):
        assert not run(lambda u=uri: _sync(org, ns, u)), uri
        assert not _stored(ch_client, org, ns, uri)
    assert run(lambda: _sync(org, ns, copy, link=view, content=COPY))
    entries = listed()
    assert {e: entry["documents_held_out"] for e, entry in entries.items()} == {mine: 4, other: 1}
    limits = {e: (x["limited_to_added_rows"], x["limited_line"]) for e, x in entries.items()}
    assert limits == {mine: (False, ""), other: (True, LIMITED_LINE)}
    found = located(checked)
    assert (found["address"], found["state"], found["reason"]) == (checked, "excluded", "person")
    assert [(h["entry_id"], h["whole"]) for h in found["holders"]] == [(mine, True)]
    assert {h["entry_id"] for h in located(shared)["holders"]} == {mine, other}

    # Refused, each writing nothing: the entry id as the confirmation, and the page the
    # entry holds for the person's words alone.
    refused = let_back(mine, typed, confirm=mine)
    assert refused.status_code == 422, refused.text[:500]
    assert refused.json()["detail"]["reason"] == "confirm_is_entry_id"
    refused = let_back(mine, units)
    assert refused.status_code == 422, refused.text[:500]
    assert refused.json()["detail"]["reason"] == "address_keeps_units"
    assert held_out() == {mine: 4, other: 1}

    # From the list: the link as a person pastes it resolves to the address the entry holds.
    done = let_back(mine, f"{typed}?usp=sharing")
    assert done.status_code == 200, done.text[:500]
    assert (done.json()["removed"], done.json()["address"]) == (True, typed)
    # From Check a link: the address its answer names.
    done = let_back(mine, found["address"])
    assert done.status_code == 200, done.text[:500]
    assert (done.json()["removed"], done.json()["address"]) == (True, checked)
    for uri in (typed, checked):
        assert run(lambda u=uri: _sync(org, ns, u)), uri
        assert _stored(ch_client, org, ns, uri)
    assert held_out() == {mine: 2, other: 1}
    after = located(checked)
    assert (after["state"], after["holders"]) == ("indexed", [])

    # Another entry still holds the shared page: it stays out, and Check a link names it.
    done = let_back(mine, shared)
    assert done.status_code == 200, done.text[:500]
    assert not run(lambda: _sync(org, ns, shared))
    assert not _stored(ch_client, org, ns, shared)
    assert [h["entry_id"] for h in located(shared)["holders"]] == [other]
    assert held_out() == {mine: 1, other: 1}

    # A link two copies answer, the stored copy by its link and the held page by its link
    # forms, is refused naming both and removes nothing; the held page's address lets it
    # back.
    refused = let_back(mine, view)
    assert refused.status_code == 422, refused.text[:500]
    detail = refused.json()["detail"]
    assert detail["reason"] == "link_ambiguous"
    assert sorted(detail["addresses"]) == sorted([held, copy])
    assert held_out() == {mine: 1, other: 1}
    done = let_back(mine, held)
    assert done.status_code == 200, done.text[:500]
    assert (done.json()["removed"], done.json()["address"]) == (True, held)
    assert run(lambda: _sync(org, ns, held))
    assert _stored(ch_client, org, ns, held) and _stored(ch_client, org, ns, copy)
    assert held_out() == {mine: 0, other: 1}
    _later_meeting_keeps_the_turns_out(url, mint_test_token, ch_client, org, ns)


def test_a_kept_out_rows_link_lets_it_back_once_its_link_pattern_is_approved(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    worker_source_org: Any,
) -> None:
    """Fails when the kept-out row's link names it, or lets it back, before the revision
    that declares the link pattern is approved; when Check a link does not then answer
    the link `excluded` for the person with its entry; when a sync on the approved spec
    stores the row before its let-back; when the let-back by that link removes nothing or
    answers another address than the row's; when the row stays out at its next sync; or
    when the let-back ends the entry or lets the person's turns back into a meeting
    written after."""
    url = control_plane_url
    org, worker = _assigned(
        url, mint_test_token, ch_client, worker_source_org, "let-back-row", reader=TABLE_READER
    )
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    scope = {"org": org, "namespace": HOME}
    turn_of = {**scope, "name": "notes"}
    # The assigned spec's first turn proves its words. The entry keeps row 8's address out
    # whole, as an erasure that purged the row leaves it; Loom stores no copy of the row.
    first = _qualified(url, worker, org, reader=TABLE_READER)
    row = assigned_uri(first["source"]["source_id"], "row-8")
    link = PATTERN.format(id="row-8")
    entry = run(lambda: _entry(org, HOME, added=[row]))

    def located() -> dict[str, Any]:
        answer = _post(url, admin, "knowledge.source.locate", {**scope, "entries": [link]})
        [answered] = answer["entries"]
        return dict(answered)

    def held_out() -> list[tuple[str, int]]:
        listed = _post(url, admin, "erasure.suppressions_list", scope)["entries"]
        return [(e["entry_id"], e["documents_held_out"]) for e in listed]

    def synced() -> tuple[str, str]:
        """The row's put in a turn of the approved spec: its status and copy address."""
        _post(url, admin, "knowledge.source.sync_now", turn_of)
        poll = {"org": org, "readers": [TABLE_READER], "profile_digests": [REVISION]}
        turn = _post(url, worker, "knowledge.source.worker.claim", poll)
        assert turn["status"] == "claimed", turn
        put = {**turn_of, "claim": turn["claim"], **_upload("row-8", ROW, source_link=link)}
        answer = _post(url, worker, "knowledge.source.worker.put", put)
        _ended(url, worker, org, turn["claim"])
        return answer["status"], answer["source_uri"]

    qualify_revision(
        url,
        admin,
        worker,
        org,
        held=DIGEST,
        digest=REVISION,
        reader=TABLE_READER,
        link_pattern=PATTERN,
        link_pattern_check=PASSED,
    )
    # The qualified revision is not yet the source's spec: its pattern names nothing, so
    # the link is not recognised and its let-back is refused with the row still held out.
    waiting = located()
    assert waiting["matches"] == [], waiting
    assert waiting["unrecognised"]["sources_without_pattern"] == ["notes"], waiting
    body = {**scope, "entry_id": entry, "address": link, "confirm": link}
    refused = _call(url, admin, "erasure.suppressions_remove", body)
    assert refused.status_code == 422, refused.text[:500]
    assert refused.json()["detail"]["reason"] == "link_not_recognised"
    assert held_out() == [(entry, 1)]

    approved = _post(url, admin, _ASSIGN, {**_assignment(org, REVISION), "reader": TABLE_READER})
    assert approved["changed"]
    [found] = located()["matches"]
    assert (found["state"], found["address"], found["reason"]) == ("excluded", row, "person")
    assert [(h["entry_id"], h["whole"]) for h in found["holders"]] == [(entry, True)]
    # The row names the person, so the entry keeps its sync on the approved spec out.
    assert synced() == ("unchanged", row)
    assert not _stored(ch_client, org, HOME, row)
    assert held_out() == [(entry, 1)]

    done = _post(url, admin, "erasure.suppressions_remove", body)
    assert (done["removed"], done["address"]) == (True, row)

    # The row's next sync stores it.
    assert synced() == ("stored", row)
    assert _stored(ch_client, org, HOME, row)
    [after] = located()["matches"]
    assert (after["state"], after["address"], after["holders"]) == ("indexed", row, [])
    assert held_out() == [(entry, 0)]
    _later_meeting_keeps_the_turns_out(url, mint_test_token, ch_client, org, HOME)
