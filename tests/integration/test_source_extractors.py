"""A source's reference extractors against a ClickHouse server, through the profile and
link writer calls in this process (`tests/integration/_in_process.py`) on the source,
items and callers of `test_source_profile.py`, with the namespace's own relation
registry: a sync pass with the shipped closing rule writes a
strong `fixes` link that `knowledge.get` reads, and the next pass over the item edited
retracts it; a writer's dry run over 250 stored items previews 200 with their matches
and writes no link, record, rule or sync state row, and the writer is refused the
apply; a mention of a person by email address writes no link and leaves no address
column holding it, while the same person named plainly is linked; and, run by the
server under test, a mirrored source's dry run previews only the copies the caller's
access list names and tells nothing of the others, a caller of another org is answered
as for a missing source and a caller without the namespace is refused before any
preview.

A defect these fail on: an extractor asserter or relation the store refuses; a link a
later pass over the edited text keeps; a preview that writes a row, counts or names a
copy its caller may not read, or answers for a source of another org or namespace; and
a contact that reaches an address column. The ops' other wire cases are the unit tests'
(`test_source_profile_extractors.py`), with the stores stubbed. Skips without
LOOM_CH_HOST; the mirrored preview and the refusals also without LOOM_BASE_URL, and on a
server that does not enforce auth."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Callable, Mapping
from itertools import batched
from typing import Any
from uuid import uuid4

import httpx
import pytest

from server.core.errors import AuthInsufficientError
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import LinksRequest
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import item_links_write, source_profile, sources
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.document_reads import handle_knowledge_get
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.item_links import LiveRow
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, mirror_uri
from server.knowledge.store import item_links as store
from server.knowledge.store import sources as sources_store
from server.operations.base import Role
from tests.integration import _mirrored_copy
from tests.integration._consolidation import process_stores
from tests.integration._in_process import stores
from tests.integration._mirrored_copy import document
from tests.integration._resources import auth_on, unique_org
from tests.integration.test_source_profile import (
    ADDRESS_COLUMNS,
    LINK_TABLES,
    NAME,
    NS,
    _as,
    _caller,
    _org_rows,
    _rows,
    _source,
    _stored,
)
from tests.integration.test_source_profile import gate_open as gate_open  # the fixture

pytestmark = pytest.mark.usefixtures("ch_target_required")

REPO = "github://acme/widgets/issues"
# The container of an item stored under REPO: its owner, repository and number.
CONTAINER = {
    "pattern": r"^github://(?P<owner>[^/]+)/(?P<repo>[^/]+)/issues/(?P<number>[0-9]+)$",
    "prefix": "github://{owner}/{repo}/issues/",
}
TICKET: dict[str, Any] = {
    "id": "ticket_refs",
    "pattern": r"\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/{project}/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}
PEOPLE: dict[str, Any] = {
    "id": "people",
    "pattern": r"@(?P<who>[A-Za-z0-9.@-]+)",
    "address": {"template": "https://people.example.com/{who}", "context": "none"},
    "output": [{"type": "mention", "entity_kind": "person", "capture": "who"}],
}
# What a dry run must leave as it found: the link rows, the records and the rule rows.
WRITTEN = (*LINK_TABLES, "loom.item_derivations", "loom.knowledge_source_rules")


def _edited(write: WriteContext, content: str) -> WriteContext:
    """The sync's next write of the item: `content` at the next revision."""
    assert write.row is not None
    n = write.row.revision + 1
    row = write.row.model_copy(update={"content": content, "revision": n, "version": n})
    return dataclasses.replace(write, prior=write.row, row=row)


async def _apply(src: KnowledgeSource, **profile: Any) -> None:
    admin = _caller(src.org, "ops@example.com", Role.ADMIN)
    sent = SourceProfile.model_validate(profile)
    answer = await _as(admin, lambda: source_profile.apply(src, sent))
    assert answer.changed


def _live(owned: Mapping[Any, LiveRow]) -> list[LiveRow]:
    return [r for r in owned.values() if not r.removed]


def _record_counts(ch_client: Any, org: str, uri: str) -> dict[str, int]:
    """The counts of the item's newest derivation record."""
    [row] = _rows(
        ch_client,
        "SELECT counts FROM loom.item_derivations FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String}",
        org=org,
        ns=NS,
        uri=uri,
    )
    return {str(k): int(v) for k, v in row["counts"].items()}


async def test_a_sync_pass_links_closing_references_and_drops_them_once_edited(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("extractors-closing")
    issue, fixed = f"{REPO}/40", f"{REPO}/12"
    async with stores():
        src = await _source(ch_client, org)
        await _apply(
            src,
            extractors=[{"default": "closing_references"}],
            container=CONTAINER,
            trust=[{"id": "closing", "rule": "closing_references"}],
        )
        closing = await _stored(org, issue, "Closes #12")
        await item_links_write.on_wave(
            [await _stored(org, fixed, "The retry loop never ends."), closing]
        )
        owned = (await store.live_owned(org, NS, [issue]))[issue]
        got = await _as(
            _caller(org, "bo@example.com", Role.VIEWER),
            lambda: handle_knowledge_get(
                KnowledgeGetInput(
                    org=org, namespace=NS, source_uri=issue, links=LinksRequest(authority="all")
                )
            ),
        )
        await item_links_write.on_wave([_edited(closing, "Closes nothing yet.")])
        after = (await store.live_owned(org, NS, [issue]))[issue]
        record = (await store.derivation_records(org, NS, [issue]))[issue]
    assert [(r.asserter, r.relation, r.to_address, r.authority_rule) for r in _live(owned)] == [
        ("extractor:tickets/closing_references@1", "fixes", fixed, "closing")
    ]
    assert got.graph is not None
    assert [(e.from_, e.to, e.relation, e.authority) for e in got.graph.edges] == [
        (issue, fixed, "fixes", "strong")
    ]
    assert _live(after) == []
    assert record.state == "current" and "extractors=" in record.profile_digest


async def test_a_writers_dry_run_previews_200_items_and_writes_nothing(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("extractors-preview")
    uris = [f"https://tracker.example.com/acme/{n}" for n in range(1, 251)]
    writer = _caller(org, "bo@example.com", Role.WRITER)

    def update(dry_run: bool) -> KnowledgeSourceUpdateInput:
        return KnowledgeSourceUpdateInput.model_validate(
            {
                "org": org,
                "namespace": NS,
                "name": NAME,
                "profile": {"extractors": [TICKET]},
                "dry_run": dry_run,
            }
        )

    def counts() -> dict[str, int]:
        return {t: _org_rows(ch_client, t, org) for t in WRITTEN}

    async with stores():
        src = await _source(ch_client, org)
        for batch in batched(enumerate(uris, 1), 25):
            await asyncio.gather(*(_stored(org, u, f"Blocked by ENG-{n}.") for n, u in batch))
        before, state = counts(), await sources_store.read_states(org, NS, {NAME: src.source_id})
        answer = await _as(writer, lambda: sources.handle_knowledge_source_update(update(True)))
        with pytest.raises(AuthInsufficientError):
            await _as(writer, lambda: sources.handle_knowledge_source_update(update(False)))
        after_state = await sources_store.read_states(org, NS, {NAME: src.source_id})
    preview = answer.preview
    assert preview is not None
    assert preview.sampled == 200 and preview.totals["added"] == 200
    assert preview.totals["matched"] == 200 and preview.truncated
    item = preview.items[0]
    n = item.source_uri.rsplit("/", 1)[1]
    (match,) = item.matches or []
    assert (match.extractor, match.field, match.text, match.outcome) == (
        "deployment/ticket_refs@1",
        "body",
        f"ENG-{n}",
        "accepted",
    )
    assert (match.span, match.before, match.after) == ((11, 11 + len(n) + 4), "Blocked by ", ".")
    assert [(a.asserter, a.to) for a in item.added] == [
        ("extractor:tickets/ticket_refs@1", f"https://tracker.example.com/ENG/{n}")
    ]
    assert preview.rules["extractors"].added == ["ticket_refs"]
    assert counts() == before and after_state == state


def _naming(ch_client: Any, org: str, needle: str) -> dict[str, int]:
    """Per table, the rows of every version whose address columns hold `needle`."""
    out = {}
    for table, columns in ADDRESS_COLUMNS.items():
        named = " OR ".join(f"position({c}, {{needle:String}}) > 0" for c in columns)
        sql = f"SELECT count() FROM {table} WHERE org = {{org:String}} AND ({named})"
        [(n,)] = ch_client.query(sql, parameters={"org": org, "needle": needle}).result_rows
        out[table] = int(n)
    return out


async def test_a_mention_by_email_address_writes_no_address_holding_it(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("extractors-contact")
    issue = f"{REPO}/41"
    text = "Ping @ada@example.com and @Ada about the retry loop."
    async with stores():
        src = await _source(ch_client, org)
        await _apply(src, person_edges=True, extractors=[PEOPLE])
        await item_links_write.on_wave([await _stored(org, issue, text)])
        owned = (await store.live_owned(org, NS, [issue]))[issue]
    assert [(r.asserter, r.relation, r.to_address) for r in _live(owned)] == [
        ("extractor:tickets/people@1", "mentions", "entity:person/ada")
    ]
    assert _record_counts(ch_client, org, issue)["contact_dropped"] == 1
    assert _naming(ch_client, org, "@example.com") == dict.fromkeys(ADDRESS_COLUMNS, 0)


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


async def test_a_mirrored_dry_run_tells_nothing_of_hidden_copies_or_other_scopes(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """A mirrored source holds 250 copies: the access list of 220 names the caller, a
    namespace admin, and that of 30 names someone else. The server under test previews
    200 of the 220 and nothing of the 30. A caller of another org is answered as for a
    missing source, and one without the namespace is refused before any preview. A
    mirrored copy is served only to a signed-in caller, so the case needs a server that
    enforces auth."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org = unique_org("extractors-mirror")
    secret = f"hidden-{uuid4().hex[:8]}"
    async with process_stores(control_plane_url):
        copy = await _mirrored_copy.install(
            org, NS, "Blocked by ENG-1.", AccessList(owner="ada"), actor=SYNC_WORKER_ACTOR
        )

        async def mirrored(n: int) -> None:
            hidden = n > 220
            name = f"{secret}-{n}" if hidden else f"item-{n}"
            await document(
                org,
                copy.mirror,
                mirror_uri(f"gdrive:{name}", copy.source),
                f"Blocked by {'HID' if hidden else 'ENG'}-{n}.",
                title=name,
                access_json=to_json(AccessList(owner="bo" if hidden else "ada")),
                tags=("source-id:" + copy.source,),
                actor=SYNC_WORKER_ACTOR,
            )

        for batch in range(2, 251, 25):
            await asyncio.gather(*(mirrored(n) for n in range(batch, min(batch + 25, 251))))
    admin = mint_test_token(
        org=org,
        namespaces=[NS],
        roles=["admin"],
        subject="ada",
        is_service_account=False,
        session_id=str(uuid4()),
    )
    body = {
        "org": org,
        "namespace": NS,
        "name": "mirrored",
        "profile": {"extractors": [TICKET]},
        "dry_run": True,
    }
    r = _post(control_plane_url, admin, "knowledge.source.update", body)
    assert r.status_code == 200, r.text[:500]
    preview = r.json()["preview"]
    assert preview["sampled"] == 200 and preview["totals"]["matched"] == 200
    assert len(preview["items"]) == 50 and preview["truncated"]
    assert secret not in r.text and "HID-" not in r.text
    assert {t: _org_rows(ch_client, t, org) for t in WRITTEN} == dict.fromkeys(WRITTEN, 0)
    # Another org's caller naming the source is answered as for a source its org lacks.
    other = unique_org("extractors-other")
    foreign = mint_test_token(org=other, namespaces=[NS], roles=["admin"], subject="ada")
    named = _post(control_plane_url, foreign, "knowledge.source.update", {**body, "org": other})
    absent = _post(
        control_plane_url,
        foreign,
        "knowledge.source.update",
        {**body, "org": other, "name": "no-such-source"},
    )
    assert named.status_code == absent.status_code == 404, named.text[:500]
    # A caller of the org without the namespace gets the namespace refusal.
    outsider = mint_test_token(org=org, namespaces=["elsewhere"], roles=["admin"], subject="ada")
    refused = _post(control_plane_url, outsider, "knowledge.source.update", body)
    assert refused.status_code == 403, refused.text[:500]
    assert all("ENG-" not in r.text for r in (named, absent, refused))
