"""erasure.export pages every section through continuations, on the real schema.

A user's seven memories, exported two a page, are followed through each section's `next`
to its last page: every row once, in key order, the same rows one call with a page large
enough answers, and every continuation answers its one section as of the first page. A
continuation sent with another principal's token is refused as not issued, and one sent
by a requester who lost the org admin role is refused before its cursor is read.

A person speaks in three meetings of one namespace. An org admin previews them by email
and exports the preview's request one row a page: each meeting is one item, once, holding
the person's passages alone, the person's fields on the first page alone, every page as of
the first, and the export of a person who is no Loom user holds no per-user section.

A defect these fail on: a page that repeats or drops a row at its edge, a continuation
read as of its own time or answering another section, a cursor that reads for another
caller, a walk that outlives the requester's role, an item served with another speaker's
words, and a person export that pages its record but not its documents.

CI runs the file under either memory authority (the ClickHouse parts and
`integration-postgres`). Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
from loom.erasure import speaker_request_from_preview

from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _speakers
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
REQUESTER = "ops@acme.test"
USER_SECTIONS = (
    "memory",
    "knowledge",
    "conversations",
    "conversation_threads",
    "agent_events",
    "audit_log",
)
PERSON_SECTIONS = ("items", "derived_rows", "decisions", "added_rows")
SECTIONS = (*PERSON_SECTIONS, *USER_SECTIONS, "read_receipts")


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _walk(url: str, token: str, org: str, first: dict[str, Any]) -> dict[str, list[Any]]:
    """Each section's rows over every page, its `next` followed to the last with the
    cursor of the call before as `last_cursor`, as a client walks it. Every continuation
    answers its one section as of the first page."""
    held: dict[str, list[Any]] = {}
    last = ""
    for name in SECTIONS:
        section = first.get(name)
        if section is None:
            continue
        held[name] = list(section["rows"])
        while (call := section["next"]) is not None:
            assert call["op"] == "erasure.export"
            body = {"org": org, **call["arguments"]}
            page = _post(
                url, token, "erasure.export", {**body, "last_cursor": last} if last else body
            )
            assert page["as_of"] == first["as_of"]
            assert [s for s in SECTIONS if page.get(s) is not None] == [name]
            last = call["arguments"]["cursor"]
            section = page[name]
            held[name] += section["rows"]
    return held


def test_a_user_export_followed_to_its_last_page_holds_each_row_once(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    url = control_plane_url
    org = unique_org("export-pages")
    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    ns, user = f"eng-{uuid.uuid4().hex[:8]}", f"ana-{uuid.uuid4().hex[:6]}"
    for i in range(7):
        scope = {"org": org, "namespace": ns, "agent": "w", "user_id": user}
        _post(url, admin, "memory.set", {**scope, "memory_key": f"k{i}", "value": f"v{i}"})
    body = {"org": org, "scope_type": "user_id", "scope_value": user, "requester": REQUESTER}

    whole = _post(url, admin, "erasure.export", {**body, "section_limit": 1000})
    first = _post(url, admin, "erasure.export", {**body, "section_limit": 2})
    assert [s for s in SECTIONS if first.get(s) is not None] == [*USER_SECTIONS, "read_receipts"]
    assert first["memory"]["count"] == 2 and first["memory"]["next"] is not None
    held = _walk(url, admin, org, first)
    assert [r["memory_key"] for r in held["memory"]] == [f"k{i}" for i in range(7)]
    assert held["memory"] == whole["memory"]["rows"]
    # The ledger and the audit log grow with every call; the walk holds each row once.
    for name in ("agent_events", "audit_log"):
        rows = [json.dumps(r, sort_keys=True) for r in held[name]]
        assert len(rows) == len(set(rows)), name

    # Another principal's continuation reads as not issued; a requester who lost the org
    # admin role is refused before the cursor is read.
    cursor = first["memory"]["next"]["arguments"]
    bo = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"], subject="bo")
    foreign = _call(url, bo, "erasure.export", {"org": org, **cursor})
    assert foreign.status_code == 422, foreign.text[:500]
    demoted = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    refused = _call(url, demoted, "erasure.export", {"org": org, **cursor})
    assert refused.status_code == 403, refused.text[:500]


def _meetings(org: str, ns: str) -> list[str]:
    """Three meetings of `ns` where the person speaks between Ben's lines; their
    addresses."""
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> list[str]:
        await sources_store.insert_source(weekly)
        return [
            await _speakers.meeting(
                weekly,
                f"Weekly planning {n}",
                [("Ana Ruiz", f"Item {n} ships Friday."), ("Ben Ortiz", f"Demo {n} then.")],
                [ANA, BEN],
            )
            for n in range(3)
        ]

    return run(seed)


def test_a_person_export_pages_the_previews_items_one_at_a_time(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    url = control_plane_url
    org = unique_org("export-person-pages")
    ns = f"eng-{uuid.uuid4().hex[:8]}"
    uris = _meetings(org, ns)
    org_admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin"])
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    answer = _post(url, org_admin, "erasure.speaker_preview", request)
    body = speaker_request_from_preview({"request": request, "answer": answer}, requester=REQUESTER)
    export = {"org": org, **{k: body[k] for k in ("scope_type", "scope_value", "requester")}}

    first = _post(url, org_admin, "erasure.export", {**export, "section_limit": 1})
    # Ana is no Loom user: the person's sections and the receipts, no per-user section.
    assert [s for s in SECTIONS if first.get(s) is not None] == [*PERSON_SECTIONS, "read_receipts"]
    assert first["scope"]["namespaces"] == [ns] and first["scope"]["user_ids"] == []
    assert first["unchecked"] == [] and first["scope_sentence"] and first["matched_ids"] is not None
    assert first["items"]["count"] == 1 and first["items"]["next"] is not None
    held = _walk(url, org_admin, org, first)
    assert sorted(item["source_uri"] for item in held["items"]) == sorted(uris)
    said = []
    for item in held["items"]:
        assert item["namespace"] == ns
        [passage] = item["passages"]
        assert "Demo" not in passage["text"]
        said.append(passage["text"].strip())
    assert sorted(said) == [f"Item {n} ships Friday." for n in range(3)]
