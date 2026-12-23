"""A person erasure's derived rows on the real schema: a Zoom transcript in which Ana
speaks, a page written from it that quotes her, a memory built from it whose value quotes
her in accented words (stored as `memory.set` writes a value, with escapes), a memory
whose earlier version quotes her and whose current one does not, and a memory in a
namespace the requester does not administer that quotes her. The preview lists the page
and the accented memory, counts the row outside its reach, and carries the fixed line the
receipt carries in the same bytes. The confirmation erases the page and the memory with
every version, scrubs the earlier version of the kept memory, leaves the row outside its
reach, and `erasure.list` answers the same counts as the receipt. A page on legal hold is
named and left until the release, counted erased only after it, and a kept page under the
same hold is neither named nor counted.

A defect these fail on: a value read as its stored JSON (its escapes never match the
person's words), a kept memory's quoting version left, a row outside the reach erased or
not counted, a held page erased before its release, counted before it or left after it,
a fixed line that differs between preview and receipt, or a list row without the counts.

CI runs the file under either memory authority (the ClickHouse parts and
`integration-postgres`). The release leg runs in this process (`hold_waits.run_released`),
on this test's namespace only. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from loom.erasure import speaker_request_from_preview

from server.erasure.domain.scope_sentences import DERIVED_LINE, HELD_SENTENCE
from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
SHIP = "We ship the export on Friday after the review."
# Every run of eight words holds an accented one, so its escaped JSON matches none.
ACCENTED = "La revisión del diseño empieza el miércoles por la mañana en la sala grande."
DEMO = "Then the demo moves to Monday morning."
MOVED = "The export date moved to the next release; the notes list the steps."
AGENT = "notes"
PAGE = "kb/export-plan.md"
KEPT_PAGE = "kb/release-notes.md"
NONE = {"document": 0, "memory": 0, "shadow": 0}
_ROWS = (
    "SELECT title, content FROM loom.documents"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_VERSIONS = (
    "SELECT count() FROM loom.memory_versions"
    " WHERE org = {org:String} AND memory_key IN {keys:Array(String)}"
)
_EDGES = (
    "SELECT count() FROM loom.operator_edges FINAL"
    " WHERE org = {org:String} AND relation = 'derived_from' AND to_key = {uri:String}"
    " AND tombstoned_at IS NULL"
)


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _rows(ch: Any, org: str, ns: str, uri: str) -> list[tuple[str, str]]:
    return list(ch.query(_ROWS, parameters={"org": org, "ns": ns, "uri": uri}).result_rows)


def _finished(url: str, token: str, org: str, erasure_id: str) -> dict[str, Any]:
    """The saga's status once it ended."""
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(_post(url, token, "erasure.status", {"org": org, "erasure_id": erasure_id}))
        return status.get("status") in ("completed", "failed", "abandoned")

    wait_until(done, max_wait=420, interval=2, description="the speaker saga's end")
    return status


def _transcript(org: str, ns: str, lines: list[tuple[str, str]]) -> str:
    """A planning meeting of `lines` in `ns`, as a recording source's sync writes it."""
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> str:
        await sources_store.insert_source(weekly)
        return await _speakers.meeting(weekly, "Planning 2026-11-03", lines, [ANA, BEN])

    return run(seed)


def _built_from(url: str, token: str, org: str, ns: str, uri: str) -> list[dict[str, Any]]:
    """A `derived_from` list naming the live revision of the document `uri`."""
    got = _post(url, token, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri})
    assert got["revision"] >= 1, got.get("revision")
    return [{"source_uri": uri, "revision": got["revision"]}]


def _page(url: str, token: str, org: str, ns: str, uri: str, text: str, built: Any) -> None:
    # Through knowledge.add, which labels no write, so the page stays in `ns`.
    body = {"org": org, "namespace": ns, "source_uri": uri, "content": f"# Plan\n\n{text}\n"}
    _post(url, token, "knowledge.add", {**body, "title": "Export plan", "derived_from": built})


def _preview_and_erase(
    url: str, token: str, org: str, ns: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Ana's preview in `ns` and the status at the end of the erasure requested from it."""
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    answer = _post(url, token, "erasure.speaker_preview", request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-3"
    )
    started = _post(url, token, "erasure.request", {"org": org, **body})
    status = _finished(url, token, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    return answer, status


def test_derived_rows_quoting_the_person_are_erased_or_scrubbed_and_counted(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    url = control_plane_url
    org, ns = unique_org("speaker-derived"), f"eng-{uuid.uuid4().hex[:8]}"
    other = f"ops-{uuid.uuid4().hex[:8]}"
    planning = _transcript(
        org, ns, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO), ("Ana Ruiz", ACCENTED)]
    )
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    writer = mint_test_token(org=org, namespaces=[ns, other], roles=["writer"], subject="cy")
    built = _built_from(url, admin, org, ns, planning)
    _page(url, admin, org, ns, PAGE, f"From the planning call: {SHIP}", built)

    def remember(namespace: str, key: str, *values: str) -> None:
        identity = {"org": org, "namespace": namespace}
        for value in values:
            body = {**identity, "agent": AGENT, "memory_key": key, "value": value}
            wrote = _post(url, writer, "memory.set", body)
            assert not wrote.get("merged_into_key") and not wrote.get("duplicate_of"), wrote
        link = {**identity, "from_key": key, "to_key": planning, "relation": "derived_from"}
        _post(url, writer, "memory.link", link)

    remember(ns, "notes/export", f"Del acta: {ACCENTED}")
    remember(ns, "notes/demo", f"Export date from the call: {SHIP}", MOVED)
    remember(other, "notes/copied", f"Copied from the call: {SHIP}")
    keys = ["notes/export", "notes/demo", "notes/copied"]

    def seeded() -> bool:
        versions = ch_client.query(_VERSIONS, parameters={"org": org, "keys": keys})
        edges = ch_client.query(_EDGES, parameters={"org": org, "uri": planning})
        return versions.result_rows[0][0] >= 4 and edges.result_rows[0][0] >= 3

    # Under the Postgres authority a preview reads the rows once ClickHouse holds them.
    wait_until(seeded, description="the derived memories' versions and edges in ClickHouse")

    answer, status = _preview_and_erase(url, admin, org, ns)
    [block] = answer["namespaces"]
    listed = {(r["kind"], r["key"]): r for r in block["derived_rows"]}
    # The kept memory quotes nobody now, so it is not listed; the copied one is counted.
    assert set(listed) == {("document", PAGE), ("memory", "notes/export")}, listed
    assert {r["basis"] for r in listed.values()} == {"quotes"}
    assert {r["path"] for r in listed.values()} == {f"derived_from {planning}"}
    # The value as written, read through its JSON escapes.
    assert listed[("memory", "notes/export")]["summary"] == f"Del acta: {ACCENTED}"
    assert block["derived_outside_scope"] == 1
    assert answer["derived_line"] == status["derived_line"] == DERIVED_LINE
    assert status["held_sentence"] == HELD_SENTENCE

    assert status["derived_erased"] == {**NONE, "document": 1, "memory": 1}, status
    assert status["derived_scrubbed"] == {**NONE, "memory": 1}, status
    assert status["derived_outside_scope"] == 1
    assert status["held_derived"] == []
    assert _rows(ch_client, org, ns, PAGE) == []

    def head(namespace: str, key: str) -> httpx.Response:
        body = {"org": org, "namespace": namespace, "agent": AGENT, "memory_key": key}
        return httpx.post(
            f"{url}/v1/memory.get",
            json=body,
            headers={"Authorization": f"Bearer {writer}"},
            timeout=30,
        )

    gone = head(ns, "notes/export")
    assert gone.status_code == 200 and gone.json()["found"] is False, gone.text[:300]
    # The kept memory keeps its current value; the row outside the reach is left whole.
    assert head(ns, "notes/demo").json()["value"] == MOVED
    assert head(other, "notes/copied").json()["value"] == f"Copied from the call: {SHIP}"

    # The list answers the receipt's counts.
    listed_rows = _post(url, admin, "erasure.list", {"org": org, "person_email": EMAIL})["rows"]
    [row] = [r for r in listed_rows if r["erasure_id"] == status["erasure_id"]]
    for field in ("derived_erased", "derived_scrubbed", "derived_outside_scope"):
        assert row[field] == status[field], (field, row)


@pytest.mark.slow
def test_a_held_derived_page_is_erased_and_counted_only_after_its_release(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    from server.erasure.app import hold_waits

    url = control_plane_url
    org, ns = unique_org("speaker-derived-held"), f"eng-{uuid.uuid4().hex[:8]}"
    planning = _transcript(org, ns, [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)])
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    built = _built_from(url, admin, org, ns, planning)
    _page(url, admin, org, ns, PAGE, f"From the planning call: {SHIP}", built)
    # A page whose earlier revision quotes Ana and whose current one does not: kept, and
    # its earlier revision scrubbed at the release while one is stored.
    _page(url, admin, org, ns, KEPT_PAGE, f"From the planning call: {SHIP}", built)
    _page(url, admin, org, ns, KEPT_PAGE, MOVED, built)
    hold = {"org": org, "namespace": ns}
    targets = [{"kind": "document", "value": u} for u in (PAGE, KEPT_PAGE)]
    placed = _post(
        url,
        admin,
        "knowledge.legal_hold.place",
        {**hold, "reason": "Matter 2026-15", "targets": targets},
    )
    hold_id = placed["hold"]["hold_id"]

    _answer, status = _preview_and_erase(url, admin, org, ns)
    # Named, not counted: the hold keeps the page whole until its release.
    assert status["held_derived"] == [{"namespace": ns, "source_uri": PAGE}], status
    assert status["derived_erased"] == NONE and status["derived_scrubbed"] == NONE, status
    assert status["held_sentence"] == HELD_SENTENCE
    assert "waiting_on_holds" not in status, status
    rows = _rows(ch_client, org, ns, PAGE)
    assert rows and all(SHIP in content for _t, content in rows), rows
    assert any(MOVED in content for _t, content in _rows(ch_client, org, ns, KEPT_PAGE))

    preview = _post(
        url, admin, "knowledge.legal_hold.release", {**hold, "hold_id": hold_id, "dry_run": True}
    )
    digest = preview["would_run"]["preview_sha256"]
    _post(
        url,
        admin,
        "knowledge.legal_hold.release",
        {**hold, "hold_id": hold_id, "confirm": hold_id, "preview_sha256": digest},
    )
    released = run(lambda: hold_waits.run_released(org, ns))
    assert released.finished >= 1 and not released.left, released
    assert _rows(ch_client, org, ns, PAGE) == []
    kept = _rows(ch_client, org, ns, KEPT_PAGE)
    assert kept and all(SHIP not in content for _t, content in kept), kept
    assert any(MOVED in content for _t, content in kept), kept

    after = _post(url, admin, "erasure.status", {"org": org, "erasure_id": status["erasure_id"]})
    assert after["derived_erased"] == {**NONE, "document": 1}, after
    assert after["derived_scrubbed"] == NONE and after["held_derived"] == [], after
    assert after["residue_count"] == 0 and after["held_sentence"] == HELD_SENTENCE
