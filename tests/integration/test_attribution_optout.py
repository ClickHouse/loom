"""A namespace's attribution opt-out on the real schema: one namespace holding two Zoom
transcripts where Ana speaks or attends and one without her. The dry run of adding her
counts the two maps and writes nothing; the confirm with its `preview_sha256` stores the
list, files one audit row of counts, and the rewrite it starts stores each map again
with her turns read as `Participant`, her name and email out of its participants and
every word kept, no older version left; a meeting written later reads her the same way.
A confirm after the namespace changed is refused, and only an admin reads the list.

A defect these fail on: a column the registry refuses, a dry run that writes, a hash the
confirm does not match, a rewrite that drops a word or leaves her name in the text, the
participants or an older version, an audit row that names her, a later write that
stores her name, and a list served to a viewer.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx

from server.knowledge.app import speaker_documents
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
DEMO = "Then the demo moves to Monday morning."
LATER = "The rollout notes go out with the release on Tuesday."
_ROWS = (
    "SELECT title, content FROM loom.documents"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_AUDIT = (
    "SELECT event_type, subject FROM loom.audit_log"
    " WHERE org = {org:String} AND event_type IN"
    " ('namespace.attribution_opt_out.changed', 'knowledge.document.rewritten')"
)


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return dict(r.json())


def test_an_opt_out_previews_rewrites_the_stored_maps_and_every_later_write(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("attribution-optout"), f"eng-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada@acme.test")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    owner = {"org": org, "namespace": ns, "owner_email": "ada@acme.test"}
    _post(url, admin, "namespace.register", owner)
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> tuple[str, str, str]:
        await sources_store.insert_source(weekly)
        planning = await _speakers.meeting(
            weekly, "Weekly planning", [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN]
        )
        standup = await _speakers.meeting(weekly, "Standup", [("Ben Ortiz", DEMO)], [ANA, BEN])
        solo = await _speakers.meeting(weekly, "Ben's notes", [("Ben Ortiz", LATER)], [BEN])
        return planning, standup, solo

    planning, standup, solo = run(seed)
    change = {**owner, "attribution_opt_out_add": [f"Ana Ruiz <{EMAIL}>"]}

    dry = _post(url, admin, "namespace.register", {**change, "dry_run": True})
    preview = dry["attribution_preview"]
    assert (preview["meeting_maps"], preview["held"], preview["mirrored"]) == (2, 0, False)
    assert len(preview["preview_sha256"]) == 64 and not dry["registered"]
    got = _post(url, admin, "namespace.get", {"org": org, "namespace": ns})
    assert got["attribution_opt_out"] == [], "a dry run writes nothing"

    # A map written since the dry run changes what the confirm would rewrite.
    late = run(lambda: _speakers.meeting(weekly, "Retro", [("Ana Ruiz", LATER)], [ANA, BEN]))
    stale = _call(url, admin, "namespace.register", {**change, **_sha(preview)})
    assert stale.status_code == 409 and stale.json()["detail"]["reason"] == "preview_changed"

    preview = _post(url, admin, "namespace.register", {**change, "dry_run": True})[
        "attribution_preview"
    ]
    done = _post(url, admin, "namespace.register", {**change, **_sha(preview)})
    assert done["attribution_preview"]["meeting_maps"] == 3
    assert done["attribution_preview"]["preview_sha256"] == ""

    def rewritten() -> bool:
        heads = run(lambda: speaker_documents.load_current(org, ns, [planning, standup, late]))
        return all("Ana Ruiz" not in d.text for d in heads.values()) and all(
            ANA not in d.turn_map.participants for d in heads.values()
        )

    wait_until(rewritten, max_wait=60, interval=1, description="the opt-out's rewrite")
    for uri in (planning, standup, late):
        for _title, content in ch_client.query(
            _ROWS, parameters={"org": org, "ns": ns, "uri": uri}
        ).result_rows:
            assert "Ana Ruiz" not in content and EMAIL not in content, content
    [(_title, text)] = ch_client.query(
        _ROWS, parameters={"org": org, "ns": ns, "uri": planning}
    ).result_rows
    assert f"Participant: {SHIP}\n\nBen Ortiz: {DEMO}" in text, "every word kept"
    assert (
        len(ch_client.query(_ROWS, parameters={"org": org, "ns": ns, "uri": solo}).result_rows) == 1
    )

    # A meeting written after the confirm reads her as Participant too.
    later = run(
        lambda: _speakers.meeting(
            weekly, "Planning again", [("Ana Ruiz", LATER), ("Ben Ortiz", DEMO)], [ANA, BEN]
        )
    )
    [(_title, text)] = ch_client.query(
        _ROWS, parameters={"org": org, "ns": ns, "uri": later}
    ).result_rows
    assert f"Participant: {LATER}\n\nBen Ortiz: {DEMO}" in text and "Ana" not in text

    # A second dry run finds nothing left to rewrite.
    again = _post(url, admin, "namespace.register", {**change, "dry_run": True})
    assert again["attribution_preview"]["meeting_maps"] == 0

    rows = ch_client.query(_AUDIT, parameters={"org": org}).result_rows
    changed = [json.loads(s) for e, s in rows if e == "namespace.attribution_opt_out.changed"]
    assert changed == [{"added": 1, "removed": 0, "meeting_maps": 3, "held": 0}]
    assert EMAIL not in json.dumps(rows) and "Ana Ruiz" not in json.dumps(rows)
    causes = [json.loads(s).get("cause") for e, s in rows if e == "knowledge.document.rewritten"]
    assert causes and set(causes) == {"attribution_opt_out"}

    shown = _post(url, admin, "namespace.get", {"org": org, "namespace": ns})
    [entry] = shown["attribution_opt_out"]
    assert entry["hint"] == "a•••@acme.test"
    seen = _post(url, viewer, "namespace.get", {"org": org, "namespace": ns})
    assert seen["attribution_opt_out"] is None


def _sha(preview: dict[str, Any]) -> dict[str, str]:
    return {"preview_sha256": preview["preview_sha256"]}


def test_a_collections_opt_out_is_previewed_then_stored_and_listed_to_its_admin(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, col = unique_org("attribution-optout-col"), f"col-plans-{uuid.uuid4().hex[:6]}"
    url = control_plane_url
    admin = mint_test_token(
        org=org,
        namespaces=[col],
        roles=["admin"],
        subject="ada@example.com",
        is_service_account=False,
    )
    _post(url, admin, "collection.create", {"org": org, "namespace": col})
    change = {"org": org, "namespace": col, "attribution_opt_out_add": [EMAIL]}

    dry = _post(url, admin, "collection.settings_set", {**change, "dry_run": True})
    assert dry["attribution_preview"]["meeting_maps"] == 0 and not dry["changed"]
    done = _post(
        url, admin, "collection.settings_set", {**change, **_sha(dry["attribution_preview"])}
    )
    assert done["changed"] and done["attribution_preview"]["added"] == 1

    listed = _post(url, admin, "collection.list", {"org": org})
    [entry] = [c for c in listed["collections"] if c["namespace"] == col]
    assert [e["hint"] for e in entry["attribution_opt_out"]] == ["a•••@acme.test"]
