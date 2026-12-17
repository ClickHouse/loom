"""Removal requests on the real schema: a viewer asks to remove a meeting, their words in
it or a decision mined from it, and reads what was done; an admin reads who asked and the
meeting a decision cites, declines, and resolves with a document action that reads
`taken` until the item's privacy removal record is `removed`; a speaker erasure that took
a request resolves it when it finishes.

A defect these fail on: a request about an item the caller cannot read told apart from an
absent one, a second request filed for one asked again, a requester's email or a cited
meeting served to someone who is not an admin, a declined request that does not open
again when asked again, a document action resolved before Loom removed the item, a
request the removal record's change does not settle, the item's address served on a
read, and an erasure's finish that misses the request it took or resolves it twice.

The meetings, decisions and removal records are written in-process; the requests and the
admins' actions go to the server. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Collection
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from server.knowledge.domain import reports as rules
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ANA = "ana@acme.com"
OLGA = "olga@acme.com"


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("removal-request")


class _People:
    """Calls over HTTP as a person: Ana reads the namespace, Olga administers it."""

    def __init__(self, url: str, org: str, ns: str, mint: Callable[..., str]) -> None:
        self.url, self.org, self.ns, self.mint = url, org, ns, mint

    async def post(
        self, who: str, op: str, *, role: str = "viewer", ns: str = "", **body: Any
    ) -> httpx.Response:
        namespace = ns or self.ns
        token = self.mint(
            org=self.org,
            namespaces=[namespace],
            roles=[role],
            subject=who,
            is_service_account=False,
        )
        async with httpx.AsyncClient(
            base_url=self.url, headers={"Authorization": f"Bearer {token}"}, timeout=120
        ) as client:
            return await client.post(
                f"/v1/{op}", json={"org": self.org, "namespace": namespace, **body}
            )

    async def call(self, who: str, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(who, op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        out: dict[str, Any] = r.json()
        return out

    async def ask(self, target: dict[str, str], remove_what: str, note: str = "") -> str:
        out = await self.call(
            ANA,
            "knowledge.reports.request_removal",
            target=target,
            remove_what=remove_what,
            note=note,
        )
        return str(out["report_id"])

    async def read(self, who: str, report_id: str, role: str = "viewer") -> dict[str, Any]:
        out = await self.call(who, "knowledge.reports.get", role=role, report_id=report_id)
        assert out["found"], out
        report: dict[str, Any] = out["report"]
        return report

    async def act(self, report_id: str, **body: Any) -> httpx.Response:
        return await self.post(
            OLGA, "knowledge.reports.update", role="admin", report_id=report_id, **body
        )


def _reason(r: httpx.Response) -> str:
    return str((r.json().get("detail") or {}).get("reason"))


def _message(r: httpx.Response) -> str:
    return str((r.json().get("detail") or {}).get("message"))


async def test_a_viewer_asks_and_reads_the_decline_and_asks_again(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    ns, other = f"rr-{uuid.uuid4().hex[:6]}", f"rr-{uuid.uuid4().hex[:6]}"
    uri = await lineage.add_meeting(org, ns)
    await lineage.add(org, ns, "docs/plain.md")
    people = _People(control_plane_url, org, ns, mint_test_token)

    report_id = await people.ask({"source_uri": uri}, "my_words", note="Please remove me.")
    assert await people.ask({"source_uri": uri}, "my_words", note="Again.") == report_id
    from server.knowledge.app.report_counts import open_report_counts

    assert (await open_report_counts(org, ns)).remove == 1

    # An unknown address, and one the caller reads in no namespace it holds a role on,
    # answer alike; a document that is no meeting or chat is refused.
    unknown = await people.post(
        ANA,
        "knowledge.reports.request_removal",
        target={"source_uri": "zoom://acme/nobody"},
        remove_what="item",
    )
    elsewhere = await people.post(
        ANA,
        "knowledge.reports.request_removal",
        ns=other,
        target={"source_uri": uri},
        remove_what="item",
    )
    assert (unknown.status_code, elsewhere.status_code) == (404, 404)
    assert _message(elsewhere).replace(uri, "<address>") == _message(unknown).replace(
        "zoom://acme/nobody", "<address>"
    )
    plain = await people.post(
        ANA,
        "knowledge.reports.request_removal",
        target={"source_uri": "docs/plain.md"},
        remove_what="item",
    )
    assert (plain.status_code, _reason(plain)) == (422, "not_discussion")

    mine = await people.read(ANA, report_id)
    assert (mine["kind"], mine["remove_what"], mine["state"]) == ("remove", "my_words", "open")
    assert (mine["requester_email"], mine["resolution_action"]) == ("", None)
    assert mine["problem"] == "Please remove me."
    admin = await people.read(OLGA, report_id, role="admin")
    assert admin["requester_email"] == ANA

    live = await people.act(report_id, action="resolve", resolution_action={"kind": "excluded"})
    assert (live.status_code, _reason(live)) == (422, "removal_not_recorded")
    declined = await people.act(
        report_id,
        action="dismiss",
        resolution_action={"kind": "declined", "reason": "Kept for the audit."},
    )
    assert declined.status_code == 200 and declined.json()["state"] == "dismissed"
    told = await people.read(ANA, report_id)
    assert told["resolution_action"] == {
        "kind": "declined",
        "ref": "",
        "reason": "Kept for the audit.",
    }

    assert await people.ask({"source_uri": uri}, "my_words", note="Please look again.") == (
        report_id
    )
    again = await people.read(ANA, report_id)
    assert (again["state"], again["resolution_action"], again["problem"]) == (
        "open",
        None,
        "Please look again.",
    )


class _Held:
    """A legal hold on every document of `uris`."""

    def __init__(self, uris: Collection[str]) -> None:
        self.uris = set(uris)

    def covers(self, source_names: Any, source_uri: str) -> tuple[int, ...]:
        return (7,) if source_uri in self.uris else ()


async def test_a_rule_removal_reads_taken_until_the_held_meeting_is_removed(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    from server.knowledge.app import document_removals
    from server.knowledge.store import reports as reports_store

    ns = f"rr-{uuid.uuid4().hex[:6]}"
    uri = await lineage.add_meeting(org, ns)
    people = _People(control_plane_url, org, ns, mint_test_token)
    report_id = await people.ask({"source_uri": uri}, "item")
    rule = {"kind": "rule_added", "ref": "r_1"}

    unrecorded = await people.act(report_id, action="resolve", resolution_action=rule)
    assert (unrecorded.status_code, _reason(unrecorded)) == (422, "removal_not_recorded")

    removed = await document_removals.privacy_remove(
        org,
        ns,
        [uri],
        cause="rule",
        source=None,
        pass_id="p_rr",
        actor="worker:knowledge-retention",
        held=_Held([uri]),
        rule_id="r_1",
    )
    assert removed.deferred == [uri]
    taken = await people.act(report_id, action="resolve", resolution_action=rule)
    assert taken.status_code == 200 and taken.json()["state"] == "taken"
    waiting = await people.read(ANA, report_id)
    assert (waiting["state"], waiting["resolution_action"]) == ("taken", {**rule, "reason": ""})
    assert waiting["assignee"] == OLGA

    # The hold is released: the record is written `removed`, and its hook settles the
    # request.
    record = await document_removals.removal_of(org, ns, uri)
    assert record is not None and record.state == "deferred"
    assert await document_removals.set_state(org, ns, [record], "removed") == [record]
    done = await people.read(ANA, report_id)
    assert done["state"] == "resolved"
    assert "address" not in done["resolution_action"] and uri not in json.dumps(
        done["resolution_action"]
    )
    stored = await reports_store.latest(org, ns, report_id)
    assert stored is not None
    assert json.loads(stored["resolution_action"])["address"] == uri


async def test_a_decision_s_meeting_is_shown_to_its_admins_alone(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    ns, other = f"rr-{uuid.uuid4().hex[:6]}", f"rr-{uuid.uuid4().hex[:6]}"
    uri = await lineage.add_meeting(org, ns)
    (key,) = await lineage.mine(org, ns, uri)
    memory_id = str((await lineage.rows(org, ns))[key]["memory_id"])
    people = _People(control_plane_url, org, ns, mint_test_token)

    report_id = await people.ask({"memory_id": memory_id}, "item")
    mine = await people.read(ANA, report_id)
    assert (mine["target_kind"], mine["target_key"], mine["cited_document"]) == (
        "memory",
        key,
        "",
    )
    admin = await people.read(OLGA, report_id, role="admin")
    assert (admin["cited_document"], admin["requester_email"]) == (uri, ANA)

    # The decision named from another namespace is answered as an id nobody holds.
    nobody = str(uuid.uuid4())
    answers = []
    for mid in (memory_id, nobody):
        r = await people.post(
            ANA,
            "knowledge.reports.request_removal",
            ns=other,
            target={"memory_id": mid},
            remove_what="item",
        )
        answers.append((r.status_code, _message(r).replace(mid, "<id>")))
    assert answers[0] == answers[1] and answers[0][0] == 404


async def test_a_speaker_erasure_finishes_the_request_it_took_once(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import ValidationError
    from server.knowledge.app import removal_requests
    from server.knowledge.app import reports as reports_app
    from server.knowledge.store import reports as reports_store

    monkeypatch.setattr(reports_app, "require_fleet", AsyncMock())
    ns, erasure = f"rr-{uuid.uuid4().hex[:6]}", str(uuid.uuid4())
    row = {
        **reports_app.blank_version(org, ns, ANA),
        "report_id": uuid.uuid4().hex,
        "kind": "remove",
        "remove_what": "my_words",
        "target_kind": "document",
        "target_key": "zoom://acme/weekly",
        "problem": "Ana Ruiz said this.",
        "actor": f"human:{ANA}",
        "written_by": ANA,
        "source_class": "asserted",
    }
    await reports_store.insert_version(row)
    found = await removal_requests.report_for_erasure(org, ["elsewhere", ns], row["report_id"])
    await removal_requests.take_for_erasure(found, erasure)
    taken = await reports_store.latest(org, ns, row["report_id"])
    assert taken is not None and taken["state"] == "taken"

    assert await removal_requests.finish_by_erasure(org, erasure) == 1
    assert await removal_requests.finish_by_erasure(org, erasure) == 0
    done = await reports_store.latest(org, ns, row["report_id"])
    assert done is not None
    assert (done["state"], done["problem"], done["reporter"]) == (
        "resolved",
        rules.NOTE_REMOVED,
        ANA,
    )
    with pytest.raises(ValidationError) as refused:
        await removal_requests.report_for_erasure(org, [ns], row["report_id"])
    assert refused.value.extra.get("reason") == "report_not_open"
