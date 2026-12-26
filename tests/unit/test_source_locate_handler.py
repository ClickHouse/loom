"""`knowledge.source.locate` over fake stores: each address answers the first state that
holds (kept out whole by a person erasure with no live head, on its source's exclusion
list, its head's, its last listing's unread row, else not seen); a stored-link match
stands only while its head still stores the link; more than `MATCHES_MAX` documents set
`more`; an entry that names nothing says what to give instead; a namespace admin is told
the source and listing state alone of an item read per item that its access does not
admit, and nothing of a mirror copy named only by its link, so hidden copies change no
answer and reach no later read; keep-out entries are read from the home namespace, a
mirror copy's included, as are exclusion lists, at the address a write tests; a copy in the
namespace whose worker has not verified its source within the bound answers withheld, as
does, to a platform admin, a live mirror copy whose source's listing, or own list, is past
its bound; every list a read binds fits one parameter; every read, the mirror's copy
stream included, is a decision read, under the tag the transport bound; a failed read or
access plan answers 503 with nothing partial, and no upstream is called. A link an
assigned source's proven link pattern reads names that source's copy of its id; until a
pattern is proven, an entry nothing else names says which sources read none; a code
host's issue link names its issue's address; a native source's document withheld under
its deletion clock answers withheld; a mirror copy past its source's recheck age is not
admitted, since admitting it would take a live recheck. A worker source's owner's copy,
stored under its suffix, is that source's and read per item; a link a link form and
another source's pattern both read answers both documents."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import aiohttp
import httpx
import pytest
from clickhouse_connect.driver.exceptions import OperationalError
from pydantic import ValidationError

from server.core import request_ids, request_work
from server.core.ch import current_query_tag, decision_reads_var, set_query_tag
from server.core.ch_params import FIELD_BYTES, rendered_width
from server.core.errors import BackendUnavailableError, NotFoundError
from server.erasure.app.speaker_entries import Holder
from server.knowledge.api.models_source_locate import KnowledgeSourceLocateInput
from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerLinkPatternCheck
from server.knowledge.app import conformance
from server.knowledge.app import source_locate as app
from server.knowledge.app.copy_freshness import SourceStamp, StampsUnread, Withheld
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    assigned_uri,
    copy_uri,
    encode_assigned_source,
)
from server.knowledge.domain.mcp_identity import ResourceIdentity, resource_uri
from server.knowledge.domain.mcp_worker_source import (
    WorkerSourceConfig,
    encode_worker_source,
    worker_copied,
)
from server.knowledge.domain.source_exclusions import Exclusion, encode
from server.knowledge.domain.source_locate import (
    CHECK_BATCH,
    ENTRY_MAX_CHARS,
    EXCLUDE_LIST_RULE,
    LOCATE_MAX_ENTRIES,
    MATCHES_MAX,
    NOT_IN_SOURCE_WORDS,
    OTHER_SOURCE_WORDS,
    UNRECOGNISED_WORDS,
)
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store.source_exclusions import StoredList
from server.settings import settings
from tests.unit.test_source_conformance import DIGEST, NOW, _report

ORG, NS, MIRROR = "acme", "docs", "docs-mirror"
# The tag the transport binds for the call: the op and its request id.
CALL_TAG = "knowledge.source.locate req-1"
WIKI_ID = "11111111-1111-4111-8111-111111111111"
DRIVE_ID = "22222222-2222-4222-8222-222222222222"
NOTES_ID = "33333333-3333-4333-8333-333333333333"
LINK = "https://example.com/page/1"
CHAT = "https://acme.slack.com/archives/C0123ABCD/p1700000000123456"
FILE = "https://drive.google.com/file/d/abc123/view"
AT = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)

WIKI = KnowledgeSource(org=ORG, namespace=NS, name="wiki", kind="notion", source_id=WIKI_ID)
DRIVE = KnowledgeSource(
    org=ORG, namespace=NS, name="drive", kind="gdrive", source_id=DRIVE_ID, access="mirrored"
)
# A source assigned to a worker subject, its copies in the mirror under their own lists.
NOTES = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="notes",
    kind="mcp",
    source_id=NOTES_ID,
    access="mirrored",
    credential_mode="worker",
    worker_subject="worker-1",
)
TASKS_ID = "44444444-4444-4444-8444-444444444444"
# A source assigned to a worker subject whose copies every reader of the namespace reads.
TASKS = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="tasks",
    kind="mcp",
    source_id=TASKS_ID,
    credential_mode="worker",
    worker_subject="worker-1",
)
PAGES_ID = "55555555-5555-4555-8555-555555555555"
PATTERN = "https://pages.example.com/p/{id}"


def pages(access: str = NAMESPACE_ACCESS) -> KnowledgeSource:
    """`pages`, a source assigned to a worker subject whose spec runs on `DIGEST`."""
    config = AssignedSourceConfig(
        version=1,
        reader="sitemap",
        ref="pages-1",
        generation=1,
        profile_digest=DIGEST,
        selection="listed",
        changed_since=False,
        max_documents=100,
        paused=False,
    )
    return encode_assigned_source(
        org=ORG,
        namespace=NS,
        name="pages",
        source_id=PAGES_ID,
        worker_subject="worker-1",
        registrant="sa:control",
        access=access,
        config=config,
        items=(AssignedItem(id="site"),),
    )


def declared(*, passed: bool, pattern: str = PATTERN) -> dict[str, Any]:
    """A sync state of `pages` whose spec declares `pattern`, its fixture check passed under
    the spec's digest, or never run."""
    check = KnowledgeSourceWorkerLinkPatternCheck(outcome="passed") if passed else None
    detail, _ = conformance.recorded(
        {},
        _report(listing=("proven", "")),
        profile_digest=DIGEST,
        done=True,
        now=NOW,
        claimed_at=NOW,
        check=check,
    )
    return conformance.pattern_recorded(detail, pattern, profile_digest=DIGEST, done=True)


def head(*, deleted: bool = False, link: str = "", tags: Sequence[str] = ()) -> HeadFacts:
    return HeadFacts(
        version=1,
        deleted=deleted,
        superseded_at=None,
        user_id="-",
        doc_id="d",
        revision=0,
        metadata={"source_link": link} if link else {},
        tags=tuple(tags),
    )


def copy(name: str, source_id: str = DRIVE_ID) -> str:
    """A mirror copy's address."""
    return f"gdrive:{name}#{source_id}"


def fits(values: Sequence[Any]) -> bool:
    """Whether `values` render to one list parameter within `FIELD_BYTES`."""
    return 2 + sum(rendered_width(v) for v in values) <= FIELD_BYTES


@dataclass
class Plan:
    """A caller's access plan: admits the `(namespace, source_uri)` pairs of `admits`, of
    which those in `aged` are past their source's recheck age, and records each check."""

    admits: set[tuple[str, str]] = field(default_factory=set)
    failed: bool = False
    unread: bool = False
    sources: tuple[str, ...] = (DRIVE_ID,)
    stale_sources: frozenset[tuple[str, str]] = frozenset()
    aged: set[tuple[str, str]] = field(default_factory=set)
    checked: list[list[tuple[str, str]]] = field(default_factory=list)
    fail_at: int = -1  # the check that fails, as one that raised sets `failed`

    async def check(self, candidates: list[dict[str, Any]], *, live: bool = True) -> list[Any]:
        # A live check asks a source about each copy past its recheck age: locate asks none.
        assert live is False, "locate asks no source"
        if self.failed:
            return []
        pairs = [(c["namespace"], c["source_uri"]) for c in candidates]
        assert len(pairs) <= CHECK_BATCH and fits(pairs)
        self.checked.append(pairs)
        if len(self.checked) - 1 == self.fail_at:
            self.failed = True
            return []
        return [
            SimpleNamespace(candidate=c)
            for c, p in zip(candidates, pairs, strict=True)
            if p in self.admits
        ]

    def past_age(self, item: Any) -> bool:
        return (item.candidate["namespace"], item.candidate["source_uri"]) in self.aged

    def listing_current(self, mirror: str, source_id: str) -> bool:
        return True


@dataclass
class Stores:
    """What the fake stores hold, and the addresses each read was asked for."""

    sources: list[KnowledgeSource] = field(default_factory=lambda: [WIKI])
    details: dict[str, dict[str, Any]] = field(default_factory=dict)  # sync state, by name
    mirror: str = ""
    heads: dict[tuple[str, str], HeadFacts] = field(default_factory=dict)
    # The (namespace, address) of each document whose newest row the label condition hides.
    hidden: set[tuple[str, str]] = field(default_factory=set)
    by_link: list[tuple[str, str]] = field(default_factory=list)
    mirror_rows: list[dict[str, Any]] = field(default_factory=list)
    # By (namespace, address): an erasure writes its entries in the namespaces it covers.
    holders: dict[tuple[str, str], tuple[Holder, ...]] = field(default_factory=dict)
    causes: dict[str, str] = field(default_factory=dict)
    exclusions: dict[str, StoredList] = field(default_factory=dict)
    unread: list[dict[str, Any]] = field(default_factory=list)
    listings: dict[str, datetime] = field(default_factory=dict)  # by source id
    access: dict[str, str] = field(default_factory=dict)  # a copy's stored list, by address
    stamps: dict[str, tuple[SourceStamp, ...]] = field(default_factory=dict)  # by namespace
    plan: Plan | None = None
    platform_admin: bool = True
    fail: str = ""
    failure: type[Exception] = OperationalError
    reads: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)  # each read's query tag
    undecided: set[str] = field(default_factory=set)  # reads sent outside decision reads
    asked: dict[str, set[str]] = field(default_factory=dict)  # read: addresses
    streamed: int = 0
    cut: Exception | None = None  # what the mirror stream raises on a row it cut or garbled

    def hold(self, address: str, *held: Holder, namespace: str = NS) -> None:
        self.holders[(namespace, address)] = held


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[Stores]:
    s = Stores()

    def read(name: str, addresses: Sequence[str] = ()) -> None:
        s.reads.append(name)
        s.tags.append(current_query_tag())
        if not decision_reads_var.get():
            s.undecided.add(name)
        s.asked.setdefault(name, set()).update(addresses)
        if s.fail == name:
            raise s.failure(name)

    async def list_sources(org: str, namespace: str) -> list[KnowledgeSource]:
        read("sources")
        return list(s.sources)

    async def read_states(org: str, namespace: str, names: Any) -> dict[str, Any]:
        return {n: {"detail": json.dumps(s.details[n])} for n in names if n in s.details}

    async def live_mirror(org: str, namespace: str) -> str:
        return s.mirror

    async def prepare(org: str, namespaces: list[str], *, keeps_stale: bool) -> Plan:
        assert keeps_stale and s.plan is not None
        return s.plan

    async def uris_by_link(
        org: str, namespace: str, links: Any, *, per_link: int, tag: str = ""
    ) -> Any:
        read("by_link")
        found = [
            (u, link)
            for u, link in s.by_link
            if link in links and (not tag or tag in s.heads.get((namespace, u), head()).tags)
        ]
        return [p for link in links for p in [f for f in found if f[1] == link][:per_link]]

    @asynccontextmanager
    async def link_copies(
        org: str, mirror: str, links: Any, *, suffix: str = ""
    ) -> AsyncIterator[Any]:
        read("link_copies")
        set_query_tag("knowledge.mirror.candidates")  # as the real stream tags its statement

        async def rows() -> AsyncIterator[dict[str, Any]]:
            ordered = sorted(s.mirror_rows, key=lambda r: (r["source_link"], r["source_uri"]))
            for row in ordered:
                if row["source_link"] in links and row["source_uri"].endswith(suffix):
                    if s.cut:
                        raise s.cut
                    s.streamed += 1
                    yield row

        yield rows()

    async def head_facts(org: str, namespace: str, uris: Any) -> dict[str, HeadFacts]:
        read("heads", uris)
        return {u: h for (ns, u), h in s.heads.items() if ns == namespace and u in uris}

    async def label_hidden(org: str, namespace: str, uris: Any) -> set[str]:
        if uris:  # with no address the store reads nothing
            read("label", uris)
        return {u for ns, u in s.hidden if ns == namespace and u in uris}

    async def holding(org: str, namespace: str, addresses: Any) -> dict[str, Any]:
        read("holders", addresses)  # `holding` binds the hashes a fitting part at a time
        return {a: h for (ns, a), h in s.holders.items() if ns == namespace and a in addresses}

    async def latest(org: str, namespace: str, hashes: Any) -> dict[str, Any]:
        by_hash = {address_sha256(a): SimpleNamespace(cause=c) for a, c in s.causes.items()}
        return {h: r for h, r in by_hash.items() if h in hashes}

    async def exclusions(org: str, namespace: str, names: list[str]) -> dict[str, StoredList]:
        read("exclusions")
        return {n: v for n, v in s.exclusions.items() if n in names}

    async def find(
        org: str, namespaces: Any, listings: Any, addresses: Any, *, shared_only: bool
    ) -> list[Any]:
        assert fits(sorted(addresses))
        read("unread", addresses)
        rows = sorted(
            (
                r
                for r in s.unread
                if r["address"] in addresses
                and r["namespace"] in namespaces
                and not (shared_only and r["item_private"])
            ),
            key=lambda r: (r["namespace"], r["address"], r["reason"]),
        )
        first: dict[str, Any] = {}
        for r in rows:  # one row an address, as the statement's LIMIT 1 BY address reads
            first.setdefault(r["address"], r)
        return list(first.values())

    async def stamps(org: str, namespaces: Any, *, ch: Any = None) -> dict[str, Any]:
        read("stamps")
        return {ns: s.stamps.get(ns, ()) for ns in namespaces}

    async def no_withholding_cards(org: str, namespaces: Any, **_: Any) -> list[Any]:
        return []  # read beside the stamps; no native source withholds here

    async def listings(org: str, pairs: Any) -> list[dict[str, Any]]:
        read("listings")
        return [
            {"namespace": ns, "source_id": sid, "started_at": s.listings[sid]}
            for ns, sid in pairs
            if sid in s.listings
        ]

    async def metadata(org: str, pairs: Any) -> list[dict[str, Any]]:
        read("metadata")
        return [
            {"namespace": ns, "source_uri": uri, "access_json": s.access.get(uri, "")}
            for ns, uri in pairs
        ]

    def no_upstream(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("locate calls no upstream")

    monkeypatch.setattr(app.source_store, "list_sources", list_sources)
    monkeypatch.setattr(app.source_store, "read_states", read_states)
    monkeypatch.setattr(app.mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(app.source_access, "prepare", prepare)
    monkeypatch.setattr(app.documents_store, "uris_by_link", uris_by_link)
    monkeypatch.setattr(app.documents_store, "link_copies", link_copies)
    monkeypatch.setattr(app, "head_facts", head_facts)
    monkeypatch.setattr(app.documents_repo, "label_hidden", label_hidden)
    monkeypatch.setattr(app.speaker_entries, "holding", holding)
    monkeypatch.setattr(app.removals_store, "latest", latest)
    monkeypatch.setattr(app.exclusions_store, "read", exclusions)
    monkeypatch.setattr(app.unread_store, "find", find)
    monkeypatch.setattr(app.access_store, "listings", listings)
    monkeypatch.setattr(app.access_store, "metadata", metadata)
    monkeypatch.setattr(app.copy_freshness, "stamps", stamps)
    monkeypatch.setattr(app.copy_freshness.catalog_store, "withholding_cards", no_withholding_cards)
    monkeypatch.setattr(app.source_access.pg, "enabled", lambda: False)
    monkeypatch.setattr(app, "current_auth", lambda: object())
    monkeypatch.setattr(app.authz, "is_platform_admin", lambda auth: s.platform_admin)
    # The worker source's registration: copies trusted an hour after their list was read.
    monkeypatch.setattr(app.source_access, "copy_bound", lambda src: 3600)
    monkeypatch.setattr(httpx.AsyncClient, "send", no_upstream)
    monkeypatch.setattr(httpx.Client, "send", no_upstream)
    yield s


def locate(*entries: str, source: str = "") -> list[dict[str, Any]]:
    body = KnowledgeSourceLocateInput(org=ORG, namespace=NS, entries=list(entries), source=source)

    async def run() -> Any:
        request_ids.bind_request(*CALL_TAG.split())  # as the transport binds the call
        with request_work.bind(request_work.RequestWork()):
            return await app.handle_knowledge_source_locate(body)

    return asyncio.run(run()).model_dump()["entries"]


def resolve_one(entry: str) -> app.Resolved:
    async def run() -> app.Resolved:
        with request_work.bind(request_work.RequestWork()):
            return await app.resolve_entry(ORG, NS, entry)

    return asyncio.run(run())


def states(entry: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    return [(m["state"], m["source"], m["address"], m["reason"]) for m in entry["matches"]]


def test_more_than_twenty_entries_an_overlong_entry_or_a_lone_surrogate_is_refused() -> None:
    """Each answers 422, an address with a lone surrogate as a link with one does: no
    statement can bind it."""

    def body(entries: list[str]) -> KnowledgeSourceLocateInput:
        return KnowledgeSourceLocateInput(org=ORG, namespace=NS, entries=entries)

    assert len(body(["notion:a"] * LOCATE_MAX_ENTRIES).entries) == LOCATE_MAX_ENTRIES
    for refused in (
        ["notion:a"] * (LOCATE_MAX_ENTRIES + 1),
        ["x" * (ENTRY_MAX_CHARS + 1)],
        [],
        ["notion:\ud800"],
        ["https://example.com/\udc00"],
    ):
        with pytest.raises(ValidationError):
            body(refused)


def test_each_address_answers_the_first_state_that_holds(stores: Stores) -> None:
    tagged = ("source:wiki",)
    stores.heads = {
        (NS, "notion:live"): head(tags=tagged),
        (NS, "notion:gone"): head(deleted=True, tags=tagged),
        (NS, "notion:kept"): head(deleted=True, tags=tagged),
        (NS, "notion:listed"): head(tags=tagged),
    }
    stores.causes = {"notion:gone": "privacy"}
    stores.hold("notion:kept", Holder("sx_1", AT, True))
    excluded = encode([Exclusion("notion:listed", "listed", "")])
    stores.exclusions = {"wiki": StoredList(WIKI_ID, excluded)}
    stores.unread = [
        {
            "namespace": NS,
            "source_id": WIKI_ID,
            "reason": "too_large",
            "rule_id": "",
            "address": "notion:big",
            "item_key": "",
            "item_private": False,
            "seen_at": AT,
        }
    ]
    out = locate("notion:live", "notion:gone", "notion:kept", "notion:listed", "notion:big", "x")
    assert [states(e) for e in out] == [
        [("indexed", "wiki", "notion:live", "")],
        [("retired", "wiki", "notion:gone", "privacy")],
        [("excluded", "wiki", "notion:kept", "person")],
        [("excluded", "wiki", "notion:listed", "excluded")],
        [("not_seen", "wiki", "notion:big", "too_large")],
        [("not_seen", "", "x", "not_listed")],
    ]
    assert out[2]["matches"][0]["holders"] == [
        {"entry_id": "sx_1", "created_at": "2026-03-04T05:06:07+00:00", "whole": True}
    ]
    assert out[3]["matches"][0]["rule_id"] == EXCLUDE_LIST_RULE
    assert out[4]["matches"][0]["seen_at"] == "2026-03-04T05:06:07+00:00"


def test_an_address_only_an_exclusion_list_holds_names_that_lists_source(stores: Stores) -> None:
    """No head, unread row or address form places the address, and two sources share its
    kind: the one exclusion list that holds it names its source."""
    other = KnowledgeSource(org=ORG, namespace=NS, name="other", kind="notion", source_id="o")
    stores.sources = [WIKI, other]
    excluded = encode([Exclusion("notion:listed", "listed", "")])
    stores.exclusions = {"wiki": StoredList(WIKI_ID, excluded)}
    [entry] = locate("notion:listed")
    assert states(entry) == [("excluded", "wiki", "notion:listed", "excluded")]
    assert entry["matches"][0]["kind"] == "notion"


def test_an_exclusion_on_a_later_link_form_answers_at_that_form(stores: Stores) -> None:
    """A file link pasted with its query: the source's exclusion list holds the link with
    no query, the second form, and no head, unread row or entry places any form. The
    match answers at the listed form, excluded, never `not_seen` at the typed one."""
    files = KnowledgeSource(org=ORG, namespace=NS, name="files", kind="gdrive", source_id="f")
    stores.sources = [WIKI, files]
    stores.exclusions = {"files": StoredList("f", encode([Exclusion(FILE, "listed", "")]))}
    [entry] = locate(f"{FILE}?usp=sharing")
    assert states(entry) == [("excluded", "files", FILE, "excluded")]
    assert entry["matches"][0]["rule_id"] == EXCLUDE_LIST_RULE


def test_a_turns_only_holder_leaves_a_live_document_indexed(stores: Stores) -> None:
    stores.heads = {(NS, "notion:live"): head(tags=("source:wiki",))}
    stores.hold("notion:live", Holder("sx_2", AT, False))
    [entry] = locate("notion:live")
    [match] = entry["matches"]
    assert (match["state"], match["holders"][0]["whole"]) == ("indexed", False)


def test_a_holder_shows_in_the_state_its_head_gives(stores: Stores) -> None:
    """A document stored again whose address an entry still holds whole answers `indexed`
    with that entry; an address only an entry's turns hold, its head retired, answers
    `retired` with that entry, never `excluded`/`person`."""
    tagged = ("source:wiki",)
    stores.heads = {
        (NS, "notion:back"): head(tags=tagged),
        (NS, "notion:old"): head(deleted=True, tags=tagged),
    }
    stores.hold("notion:back", Holder("sx_4", AT, True))
    stores.hold("notion:old", Holder("sx_5", AT, False))
    back, old = locate("notion:back", "notion:old")
    assert [(m["state"], m["reason"], m["holders"]) for e in (back, old) for m in e["matches"]] == [
        (
            "indexed",
            "",
            [{"entry_id": "sx_4", "created_at": "2026-03-04T05:06:07+00:00", "whole": True}],
        ),
        (
            "retired",
            "",
            [{"entry_id": "sx_5", "created_at": "2026-03-04T05:06:07+00:00", "whole": False}],
        ),
    ]


def test_a_stored_link_match_stands_while_its_head_stores_the_link(stores: Stores) -> None:
    stores.by_link = [("notion:a", LINK), ("notion:b", LINK)]
    stores.heads = {
        (NS, "notion:a"): head(link=LINK, tags=("source:wiki",)),
        (NS, "notion:b"): head(link="https://example.com/other"),
    }
    [entry] = locate(LINK)
    assert states(entry) == [("indexed", "wiki", "notion:a", "")]
    assert (entry["more"], entry["unrecognised"]) == (False, None)


def test_past_the_bound_an_entry_answers_more(stores: Stores) -> None:
    uris = [f"notion:{i:02}" for i in range(MATCHES_MAX + 1)]
    stores.by_link = [(u, LINK) for u in uris]
    stores.heads = {(NS, u): head(link=LINK) for u in uris}
    [entry] = locate(LINK)
    assert len(entry["matches"]) == MATCHES_MAX and entry["more"] is True


def test_an_entry_that_names_nothing_says_what_to_give_instead(stores: Stores) -> None:
    [chat, other] = locate(CHAT, "https://example.com/nothing")
    assert chat["matches"] == [] and chat["unrecognised"]["kinds_not_reading"] == ["slack"]
    assert chat["unrecognised"]["message"].startswith("link not recognised")
    assert other["unrecognised"]["kinds_not_reading"] == []
    assert (chat["more"], other["more"]) == (False, False)


def test_a_full_read_that_confirms_nothing_still_answers_more(stores: Stores) -> None:
    """Every row the stored-link read gave no longer stores the link: the documents past
    its bound were never read, so the entry names nothing and says more may match."""
    uris = [f"notion:{i:02}" for i in range(MATCHES_MAX + 1)]
    stores.by_link = [(u, LINK) for u in uris]
    stores.heads = {(NS, u): head(link="https://example.com/moved") for u in uris}
    [entry] = locate(LINK)
    assert entry["matches"] == [] and entry["unrecognised"]["message"] == UNRECOGNISED_WORDS
    assert entry["more"] is True


def test_a_document_the_label_condition_hides_is_not_located(stores: Stores) -> None:
    """A document whose newest row carries a removal that lapsed for the caller is served
    to it by no read: found by its stored link it adds no match and no `more`, and named by
    its address it answers as an address Loom holds nothing at, as `knowledge.get` answers
    it. A call about another source is not told the address is another source's either:
    every answer is the one Loom gives with no document stored there."""
    other = KnowledgeSource(org=ORG, namespace=NS, name="other", kind="notion", source_id="o")
    stores.sources = [WIKI, other]
    stores.by_link = [("notion:closed", LINK), ("notion:open", LINK)]
    stores.heads = {
        (NS, "notion:closed"): head(link=LINK, tags=("source:wiki",)),
        (NS, "notion:open"): head(link=LINK, tags=("source:wiki",)),
    }
    stores.hidden = {(NS, "notion:closed")}
    by_link, by_address = locate(LINK, "notion:closed")
    [narrowed] = locate("notion:closed", source="other")
    assert states(by_link) == [("indexed", "wiki", "notion:open", "")]
    assert by_link["more"] is False
    assert states(by_address) == [("not_seen", "", "notion:closed", "not_listed")]
    assert states(narrowed) == [("not_seen", "", "notion:closed", "not_listed")]
    assert stores.asked["label"] >= {"notion:closed", "notion:open"}
    stores.by_link, stores.hidden = [("notion:open", LINK)], set()
    del stores.heads[(NS, "notion:closed")]
    assert [*locate(LINK, "notion:closed"), *locate("notion:closed", source="other")] == [
        by_link,
        by_address,
        narrowed,
    ]


def test_a_namespace_admin_is_told_only_the_source_of_an_item_not_admitted(
    stores: Stores,
) -> None:
    stores.sources = [WIKI, DRIVE]
    stores.mirror, stores.platform_admin = MIRROR, False
    shut, open_ = f"gdrive:shut#{DRIVE_ID}", f"gdrive:open#{DRIVE_ID}"
    stores.heads = {(MIRROR, shut): head(), (MIRROR, open_): head()}
    stores.plan = Plan(admits={(MIRROR, open_)})
    stores.hold(shut, Holder("sx_3", AT, True))
    [hidden, shown] = locate(shut, open_)
    assert hidden["matches"] == [
        {
            "source": "drive",
            "kind": "gdrive",
            "state": "",
            "address": "",
            "reason": "",
            "rule_id": "",
            "holders": [],
            "listing_state": "fresh",
            "seen_at": "",
        }
    ]
    assert states(shown) == [("indexed", "drive", open_, "")]


def test_a_mirror_copy_named_by_its_link_shows_only_once_admitted(stores: Stores) -> None:
    stores.sources = [WIKI, DRIVE]
    stores.mirror, stores.platform_admin = MIRROR, False
    shut, open_ = f"gdrive:shut#{DRIVE_ID}", f"gdrive:open#{DRIVE_ID}"
    stores.mirror_rows = [
        {"namespace": MIRROR, "source_uri": u, "source_link": LINK} for u in (open_, shut)
    ]
    stores.heads = {
        (MIRROR, u): head(link=LINK, tags=(f"source-id:{DRIVE_ID}",)) for u in (open_, shut)
    }
    stores.plan = Plan(admits={(MIRROR, open_)})
    [entry] = locate(LINK)
    assert states(entry) == [("indexed", "drive", open_, "")]
    assert entry["more"] is False


def test_a_platform_admin_sees_every_mirror_copy(stores: Stores) -> None:
    stores.sources = [WIKI, DRIVE]
    stores.mirror = MIRROR
    shut = f"gdrive:shut#{DRIVE_ID}"
    stores.heads = {(MIRROR, shut): head(deleted=True)}
    [entry] = locate(shut)
    assert states(entry) == [("retired", "drive", shut, "")]


@pytest.mark.parametrize("broken", ["failed", "unread"])
def test_a_failed_access_plan_answers_503(stores: Stores, broken: str) -> None:
    stores.sources = [WIKI, DRIVE]
    stores.mirror, stores.platform_admin = MIRROR, False
    stores.heads = {(MIRROR, f"gdrive:a#{DRIVE_ID}"): head()}
    stores.plan = Plan(**{broken: True})
    with pytest.raises(BackendUnavailableError):
        locate(f"gdrive:a#{DRIVE_ID}")


@pytest.mark.parametrize(
    ("read", "failure"),
    [
        ("sources", OperationalError),
        ("by_link", OSError),
        ("heads", OperationalError),
        ("holders", ValueError),  # past the entry bound, or an entry that does not decode
        ("exclusions", OperationalError),
        ("unread", OperationalError),
    ],
)
def test_a_failed_read_answers_503_with_nothing_partial(
    stores: Stores, read: str, failure: type[Exception]
) -> None:
    stores.heads = {(NS, "notion:live"): head(tags=("source:wiki",))}
    stores.fail, stores.failure = read, failure
    with pytest.raises(BackendUnavailableError):
        locate("notion:live")


def test_a_fault_of_the_build_is_not_answered_as_a_failed_read(stores: Stores) -> None:
    """A programming error surfaces as itself (a 500 with its traceback), never as a 503
    that asks the caller to resend."""
    stores.fail, stores.failure = "sources", KeyError
    with pytest.raises(KeyError):
        locate("notion:live")


def test_a_call_about_one_source_keeps_only_its_stored_link_matches(stores: Stores) -> None:
    other = KnowledgeSource(org=ORG, namespace=NS, name="other", kind="notion", source_id="o")
    stores.sources = [WIKI, other]
    stores.by_link = [("notion:a", LINK), ("notion:b", LINK)]
    stores.heads = {
        (NS, "notion:a"): head(link=LINK, tags=("source:wiki",)),
        (NS, "notion:b"): head(link=LINK, tags=("source:other",)),
    }
    [entry] = locate(LINK, source="wiki")
    assert states(entry) == [("indexed", "wiki", "notion:a", "")]


def test_a_call_about_one_source_reads_only_its_documents_by_link(stores: Stores) -> None:
    """Another source's documents sorted first would fill the read's bound of
    `MATCHES_MAX + 1` and push the source's own document out: the read holds to the
    source's tag."""
    other = KnowledgeSource(org=ORG, namespace=NS, name="other", kind="notion", source_id="o")
    stores.sources = [WIKI, other]
    theirs = [f"notion:a-{i:02}" for i in range(MATCHES_MAX + 4)]
    stores.by_link = [(u, LINK) for u in [*theirs, "notion:b"]]
    stores.heads = {(NS, u): head(link=LINK, tags=("source:other",)) for u in theirs}
    stores.heads[(NS, "notion:b")] = head(link=LINK, tags=("source:wiki",))
    [entry] = locate(LINK, source="wiki")
    assert states(entry) == [("indexed", "wiki", "notion:b", "")]
    assert entry["more"] is False


def test_a_call_about_one_source_streams_only_its_mirror_copies(stores: Stores) -> None:
    """The stream holds to the source's copy suffix: another source's copies of the link,
    however many, are not sent, so they take none of the statement's time bound."""
    box_id = "66666666-6666-4666-8666-666666666666"
    box = KnowledgeSource(
        org=ORG, namespace=NS, name="box", kind="gdrive", source_id=box_id, access="mirrored"
    )
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE, box], MIRROR, False
    ours, theirs = copy("ours"), copy("theirs", box_id)
    stores.mirror_rows = [
        {"namespace": MIRROR, "source_uri": u, "source_link": LINK} for u in (ours, theirs)
    ]
    stores.heads = {
        (MIRROR, ours): head(link=LINK, tags=(f"source-id:{DRIVE_ID}",)),
        (MIRROR, theirs): head(link=LINK, tags=(f"source-id:{box_id}",)),
    }
    stores.plan = Plan(admits={(MIRROR, ours), (MIRROR, theirs)}, sources=(DRIVE_ID, box_id))
    [entry] = locate(LINK, source="drive")
    assert states(entry) == [("indexed", "drive", ours, "")]
    assert stores.streamed == 1


def test_a_call_about_one_source_that_finds_nothing_speaks_of_that_source_alone(
    stores: Stores,
) -> None:
    """Only another source's document stores the link: the call about one source reads
    none of it, so its words say nothing of this source names it, never that no document
    stores it. Asked about the whole namespace, the link answers that document."""
    other = KnowledgeSource(org=ORG, namespace=NS, name="other", kind="notion", source_id="o")
    stores.sources = [WIKI, other]
    stores.by_link = [("notion:theirs", LINK)]
    stores.heads = {(NS, "notion:theirs"): head(link=LINK, tags=("source:other",))}
    [narrowed] = locate(LINK, source="wiki")
    assert narrowed["matches"] == [] and narrowed["unrecognised"]["message"] == NOT_IN_SOURCE_WORDS
    [whole] = locate(LINK)
    assert states(whole) == [("indexed", "other", "notion:theirs", "")]


def test_a_call_about_an_unknown_source_answers_not_found_from_one_registry_read(
    stores: Stores,
) -> None:
    stores.sources = [WIKI]
    with pytest.raises(NotFoundError) as refused:
        locate(LINK, source="nowhere")
    assert refused.value.to_detail() == {
        "code": "SOURCE_NOT_FOUND",
        "message": f"no document source 'nowhere' in {NS!r}",
    }
    [entry] = locate(LINK, source=" Wiki ")  # a name matched as the source ops match it
    assert entry["matches"] == [] and entry["unrecognised"]["message"] == NOT_IN_SOURCE_WORDS
    assert stores.reads.count("sources") == 2  # once a call


def test_resolve_entry_answers_each_address_and_the_unrecognised_words(stores: Stores) -> None:
    stores.heads = {(NS, "notion:live"): head(tags=("source:wiki",))}
    assert resolve_one(" notion:live ").addresses == (("wiki", "notion:live"),)
    nothing = resolve_one(CHAT)
    assert nothing.addresses == () and nothing.unrecognised.startswith("link not recognised")


def test_resolve_entry_answers_an_entry_the_op_refuses_as_unrecognised(stores: Stores) -> None:
    """An entry empty once trimmed, longer than the op takes or holding a lone surrogate
    names no document: the unrecognised words, with nothing read."""
    for refused in ("", "  ", "x" * (ENTRY_MAX_CHARS + 1), "https://example.com/\ud800"):
        resolved = resolve_one(refused)
        assert (resolved.addresses, resolved.listing_only) == ((), ())
        assert resolved.unrecognised == UNRECOGNISED_WORDS
    assert stores.reads == []


def test_resolve_entry_answers_both_addresses_of_a_link_two_sources_store(stores: Stores) -> None:
    """One source's copy is indexed and another's retired copy is kept out whole by an
    entry: each comes back with its source, so a caller can tell the link names two
    documents."""
    other = KnowledgeSource(org=ORG, namespace=NS, name="other", kind="notion", source_id="o")
    stores.sources = [WIKI, other]
    stores.by_link = [("notion:a", LINK), ("notion:b", LINK)]
    stores.heads = {
        (NS, "notion:a"): head(link=LINK, tags=("source:wiki",)),
        (NS, "notion:b"): head(deleted=True, link=LINK, tags=("source:other",)),
    }
    stores.hold("notion:b", Holder("sx_6", AT, True))
    resolved = resolve_one(LINK)
    assert resolved.addresses == (("wiki", "notion:a"), ("other", "notion:b"))
    assert (resolved.unrecognised, resolved.listing_only) == ("", ())
    [entry] = locate(LINK)
    assert states(entry) == [
        ("indexed", "wiki", "notion:a", ""),
        ("excluded", "other", "notion:b", "person"),
    ]


def test_resolve_entry_answers_only_the_source_of_an_item_not_admitted(stores: Stores) -> None:
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, False
    shut = copy("shut")
    stores.heads = {(MIRROR, shut): head()}
    stores.plan = Plan()
    resolved = resolve_one(shut)
    assert (resolved.addresses, resolved.unrecognised, resolved.listing_only) == (
        (),
        "",
        ("drive",),
    )


def test_with_sign_in_off_no_caller_is_a_platform_admin(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No auth context gives the plan an empty scope: a mirror match answers its listing
    state alone, as to any namespace admin the plan admits nothing."""
    monkeypatch.setattr(app, "current_auth", lambda: None)
    monkeypatch.setattr(app.authz, "is_platform_admin", lambda auth: auth is not None)
    stores.sources, stores.mirror = [WIKI, DRIVE], MIRROR
    stores.plan = Plan(sources=())
    shut = copy("shut")
    stores.heads = {(MIRROR, shut): head()}
    [entry] = locate(shut)
    assert [(m["source"], m["state"], m["address"]) for m in entry["matches"]] == [
        ("drive", "", "")
    ]


def test_a_mirrored_drive_file_answers_once_at_its_suffixed_address(stores: Stores) -> None:
    """Held, it answers one `indexed` match at its `mirror_uri` address to an admitted
    admin, never a second `not_seen` for its stored link; purged and kept out by an entry
    of the home namespace, `excluded`/`person` with that entry to a platform admin, and its
    listing state alone to an admin the check does not admit, held or not."""
    stored = f"{FILE}#{DRIVE_ID}"
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, False
    stores.heads = {(MIRROR, stored): head(link=FILE, tags=(f"source-id:{DRIVE_ID}",))}
    stores.mirror_rows = [{"namespace": MIRROR, "source_uri": stored, "source_link": FILE}]
    stores.plan = Plan(admits={(MIRROR, stored)})
    [held] = locate(FILE)
    assert states(held) == [("indexed", "drive", stored, "")]

    stores.plan = Plan()
    [hidden] = locate(FILE)
    assert [(m["source"], m["state"], m["listing_state"]) for m in hidden["matches"]] == [
        ("drive", "", "fresh")
    ]

    # Purged: no head and no row stores its link; the home namespace's entry holds it.
    stores.heads, stores.mirror_rows = {}, []
    stores.hold(stored, Holder("sx_9", AT, True))
    [purged_hidden] = locate(FILE)
    assert purged_hidden == hidden
    stores.platform_admin = True
    [purged] = locate(FILE)
    assert states(purged) == [("excluded", "drive", stored, "person")]
    assert [h["entry_id"] for h in purged["matches"][0]["holders"]] == ["sx_9"]
    # An entry is never looked for in the mirror: `holding` answers for the home namespace.
    stores.holders = {(MIRROR, stored): (Holder("sx_9", AT, True),)}
    [unheld] = locate(FILE)
    assert states(unheld) == [("not_seen", "drive", stored, "not_listed")]


def test_a_mirrored_worker_copy_is_held_at_its_address_in_the_namespace(stores: Stores) -> None:
    """A worker's put tests the keep-out entries at the copy's address in the namespace,
    without the suffix its mirrored source stores the copy under: an entry there keeps the
    retired copy out, found by its link and by its stored address alike."""
    stores.sources, stores.mirror = [WIKI, NOTES], MIRROR
    stored, plain = copy_uri(NOTES, "doc-1"), assigned_uri(NOTES_ID, "doc-1")
    assert stored != plain
    stores.heads = {
        (MIRROR, stored): head(deleted=True, link=LINK, tags=(f"source-id:{NOTES_ID}",))
    }
    stores.mirror_rows = [{"namespace": MIRROR, "source_uri": stored, "source_link": LINK}]
    stores.hold(plain, Holder("sx_7", AT, True))
    by_link, by_address = locate(LINK, stored)
    for entry in (by_link, by_address):
        assert states(entry) == [("excluded", "notes", stored, "person")]
        assert [h["entry_id"] for h in entry["matches"][0]["holders"]] == ["sx_7"]
    assert stores.asked["holders"] == {plain}


def test_a_mirrored_worker_copy_on_its_exclusion_list_answers_excluded(stores: Stores) -> None:
    """A worker source's exclusion list names a document by its address in the namespace,
    without the suffix its mirrored source stores the copy under: the retired copy answers
    `excluded` by that list, found by its link and by its stored address alike."""
    stores.sources, stores.mirror = [WIKI, NOTES], MIRROR
    stored, plain = copy_uri(NOTES, "doc-1"), assigned_uri(NOTES_ID, "doc-1")
    stores.heads = {
        (MIRROR, stored): head(deleted=True, link=LINK, tags=(f"source-id:{NOTES_ID}",))
    }
    stores.mirror_rows = [{"namespace": MIRROR, "source_uri": stored, "source_link": LINK}]
    stores.exclusions = {"notes": StoredList(NOTES_ID, encode([Exclusion(plain, "doc-1", "")]))}
    by_link, by_address = locate(LINK, stored)
    for entry in (by_link, by_address):
        assert states(entry) == [("excluded", "notes", stored, "excluded")]
        assert entry["matches"][0]["rule_id"] == EXCLUDE_LIST_RULE


HANDBOOK_ID = "77777777-7777-4777-8777-777777777777"


def test_an_owners_copy_a_worker_source_keeps_is_its_own_read_per_item(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker source whose owner's copy the sync keeps stores it under its suffix
    (`resource_uri`): the address is that source's and is read in the mirror, so a platform
    admin is told its state there, and an admin the check does not admit its source and
    listing state alone, stored or not."""
    monkeypatch.setattr(settings, "knowledge_source_worker_copies_enabled", True)
    config = WorkerSourceConfig(
        version=1,
        worker_id=UUID(int=3),
        profile_digest=DIGEST,
        approval_generation=1,
        owner_connection_id=UUID(int=4),
        owner_connection_generation=1,
        selection_generation=1,
        mode="snapshot",
        reader_policy="owner_only",
    )
    handbook = encode_worker_source(
        org=ORG,
        namespace=NS,
        name="handbook",
        source_id=UUID(HANDBOOK_ID),
        owner="alice",
        config=config,
        selection=(ResourceIdentity(type="resource", id="doc-1"),),
    )
    assert worker_copied(handbook)
    stored = resource_uri(HANDBOOK_ID, "doc-1")
    stores.sources, stores.mirror = [WIKI, handbook], MIRROR
    stores.heads = {(MIRROR, stored): head(tags=(f"source-id:{HANDBOOK_ID}",))}
    stores.listings = {HANDBOOK_ID: datetime.now(UTC) - timedelta(minutes=5)}
    [indexed] = locate(stored)
    assert states(indexed) == [("indexed", "handbook", stored, "")]

    stores.platform_admin, stores.plan = False, Plan(sources=(HANDBOOK_ID,))
    [hidden] = locate(stored)
    assert [
        (m["source"], m["kind"], m["state"], m["address"], m["listing_state"])
        for m in hidden["matches"]
    ] == [("handbook", "mcp", "", "", "fresh")]
    stores.heads = {}
    assert locate(stored) == [hidden]


def test_a_copy_no_worker_verified_in_time_answers_withheld(stores: Stores) -> None:
    """A copy in the namespace of a source assigned to a worker subject is served to no
    reader once its worker's last verified turn is older than the bound, so it answers
    `withheld`: `unverified_copy`, and `stale_copy` past the copy age bound. A verified
    source's copy answers `indexed`; a retired copy keeps its own state."""
    stores.sources = [WIKI, TASKS]
    copy_a, copy_b = assigned_uri(TASKS_ID, "doc-a"), assigned_uri(TASKS_ID, "doc-b")
    tagged = (f"source-id:{TASKS_ID}",)
    stores.heads = {(NS, copy_a): head(tags=tagged), (NS, copy_b): head(deleted=True, tags=tagged)}
    now = datetime.now(UTC)
    ages = {"verified": timedelta(0), "late": timedelta(days=2), "old": timedelta(days=8)}
    answers = {}
    for name, age in ages.items():
        stores.stamps = {NS: (SourceStamp(TASKS_ID, now - age),)}
        answers[name] = [states(e) for e in locate(copy_a, copy_b)]
    retired = [("retired", "tasks", copy_b, "")]
    assert answers == {
        "verified": [[("indexed", "tasks", copy_a, "")], retired],
        "late": [[("withheld", "tasks", copy_a, "unverified_copy")], retired],
        "old": [[("withheld", "tasks", copy_a, "stale_copy")], retired],
    }


def test_a_withheld_copy_is_named_only_at_an_address_its_entry_gives(stores: Stores) -> None:
    """A live copy no reader is served, its worker's last verified turn older than the
    bound, is not found by its stored link: a link names only what a read serves. Named by
    its address it answers `withheld`; once its worker verified the source, its link finds
    it. A retired copy found by its link answers `retired` whatever the bound, and reads no
    stamp, so unread stamps leave it answered while the live copy's link answers 503. A
    link the live copy's head no longer stores does not stand, so unread stamps judge
    nothing there: it names nothing."""
    stores.sources = [WIKI, TASKS]
    copy_a, copy_b = assigned_uri(TASKS_ID, "doc-a"), assigned_uri(TASKS_ID, "doc-b")
    gone = "https://example.com/page/2"
    tags = ("source:tasks", f"source-id:{TASKS_ID}")
    stores.heads = {
        (NS, copy_a): head(link=LINK, tags=tags),
        (NS, copy_b): head(deleted=True, link=gone, tags=tags),
    }
    stores.by_link = [(copy_a, LINK), (copy_b, gone)]
    retired = [("retired", "tasks", copy_b, "")]
    now = datetime.now(UTC)
    stores.stamps = {NS: (SourceStamp(TASKS_ID, now - timedelta(days=2)),)}
    by_link, by_address, by_gone = locate(LINK, copy_a, gone)
    assert by_link["matches"] == [] and by_link["unrecognised"]["message"] == UNRECOGNISED_WORDS
    assert states(by_address) == [("withheld", "tasks", copy_a, "unverified_copy")]
    assert states(by_gone) == retired
    stores.stamps = {NS: (SourceStamp(TASKS_ID, now),)}
    verified, verified_gone = locate(LINK, gone)
    assert (states(verified), states(verified_gone)) == (
        [("indexed", "tasks", copy_a, "")],
        retired,
    )
    stores.fail = "stamps"
    stores.reads.clear()
    assert states(locate(gone)[0]) == retired
    assert "stamps" not in stores.reads
    with pytest.raises(BackendUnavailableError):
        locate(LINK)
    moved = "https://example.com/page/3"
    stores.by_link.append((copy_a, moved))  # an earlier row of the copy stored this link
    [by_moved] = locate(moved)
    assert by_moved["matches"] == [] and by_moved["unrecognised"]["message"] == UNRECOGNISED_WORDS


def test_copy_stamps_that_cannot_be_read_answer_503(stores: Stores) -> None:
    """Read as none, every copy of a worker source past its bound would answer
    `indexed`: no answer is given."""
    stores.sources = [WIKI, TASKS]
    stores.heads = {(NS, assigned_uri(TASKS_ID, "doc-a")): head(tags=(f"source-id:{TASKS_ID}",))}
    stores.fail = "stamps"
    with pytest.raises(BackendUnavailableError):
        locate(assigned_uri(TASKS_ID, "doc-a"))
    # An address that is no copy address reads no stamp.
    stores.heads[(NS, "notion:live")] = head(tags=("source:wiki",))
    assert states(locate("notion:live")[0]) == [("indexed", "wiki", "notion:live", "")]


async def test_a_live_head_judged_with_no_withhold_state_read_refuses() -> None:
    """Fails when `_withheld` answers a live document of the home namespace while the call
    read no withhold state for it: read as nothing, the document would answer `indexed`.
    An address with no live head is judged by nothing and needs no state."""
    view: Any = SimpleNamespace(org=ORG, namespace=NS)
    found = app._Found(heads={(NS, "x"): head(), (NS, "gone"): head(deleted=True)})
    with pytest.raises(StampsUnread):
        await app._withheld(view, {"x"}, found)
    assert await app._withheld(view, {"gone", "unheld"}, found) == {}


def test_a_namespace_admin_is_shown_the_first_shared_unread_row(stores: Stores) -> None:
    """Each address reads its first row the caller may be shown: a namespace admin's is
    the first shared one, a platform admin's the first of all."""
    stores.sources = [WIKI, DRIVE]
    stores.unread = [
        {
            "namespace": NS,
            "source_id": sid,
            "reason": reason,
            "rule_id": "",
            "address": "notion:big",
            "item_key": "",
            "item_private": private,
            "seen_at": AT,
        }
        for sid, reason, private in ((DRIVE_ID, "excluded", True), (WIKI_ID, "too_large", False))
    ]
    stores.platform_admin = False
    [shared] = locate("notion:big")
    stores.platform_admin = True
    [every] = locate("notion:big")
    assert (states(shared), states(every)) == (
        [("not_seen", "wiki", "notion:big", "too_large")],
        [("excluded", "drive", "notion:big", "excluded")],
    )


def test_a_platform_admin_is_told_a_copy_is_withheld_only_past_its_bound(stores: Stores) -> None:
    """A copy the sync read with its listing is judged by that listing's start, never by a
    `checked_at` it does not carry; a worker copy by its own list's `checked_at` against its
    source's bound."""
    now = datetime.now(UTC)
    stores.sources, stores.mirror = [WIKI, DRIVE, NOTES], MIRROR
    synced, late, fresh_worker = copy("synced"), copy_uri(NOTES, "late"), copy_uri(NOTES, "fresh")
    tags = {synced: DRIVE_ID, late: NOTES_ID, fresh_worker: NOTES_ID}
    stores.heads = {(MIRROR, u): head(tags=(f"source-id:{sid}",)) for u, sid in tags.items()}
    stores.access = {
        synced: to_json(AccessList(anyone=True)),
        late: to_json(AccessList(anyone=True, checked_at=(now - timedelta(hours=2)).isoformat())),
        fresh_worker: to_json(AccessList(anyone=True, checked_at=now.isoformat())),
    }
    stores.listings = {DRIVE_ID: now - timedelta(minutes=5)}
    out = locate(synced, late, fresh_worker)
    assert [states(e) for e in out] == [
        [("indexed", "drive", synced, "")],
        [("withheld", "notes", late, "acl_stale")],
        [("indexed", "notes", fresh_worker, "")],
    ]
    # A listing older than the permission bound withholds every copy it read.
    bound = settings.knowledge_source_acl_stale_seconds
    stores.listings = {DRIVE_ID: now - timedelta(seconds=bound + 60)}
    [old] = locate(synced)
    assert states(old) == [("withheld", "drive", synced, "acl_stale")]


def _mirror_link(stores: Stores, admitted: Sequence[str], hidden: Sequence[str]) -> None:
    stores.mirror_rows = [
        {"namespace": MIRROR, "source_uri": u, "source_link": LINK} for u in [*admitted, *hidden]
    ]
    stores.heads = {
        (MIRROR, u): head(link=LINK, tags=(f"source-id:{DRIVE_ID}",)) for u in [*admitted, *hidden]
    }
    stores.plan = Plan(admits={(MIRROR, u) for u in admitted})


@pytest.mark.parametrize(("admitted", "shown", "more"), [(20, MATCHES_MAX, True), (10, 10, False)])
def test_copies_the_admin_may_not_read_change_no_byte_of_the_answer(
    stores: Stores, admitted: int, shown: int, more: bool
) -> None:
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, False
    visible = [copy(f"doc-{i:02}") for i in range(admitted)]
    # Interleaved with the visible ones in address order.
    hidden = [copy("doc-00a"), copy(f"doc-{admitted // 2:02}a"), copy(f"doc-{admitted - 1:02}a")]
    other = "https://example.com/other"
    stores.by_link = [("notion:home", other)]
    home = {(NS, "notion:home"): head(link=other, tags=("source:wiki",))}
    _mirror_link(stores, visible, hidden)
    stores.heads.update(home)
    with_hidden = locate(LINK, other)
    for read in ("heads", "holders", "unread"):
        assert not (stores.asked.get(read, set()) & set(hidden)), read

    _mirror_link(stores, visible, [])
    stores.heads.update(home)
    assert locate(LINK, other) == with_hidden
    entry, second = with_hidden
    assert (len(entry["matches"]), entry["more"]) == (shown, more)
    assert [m["address"] for m in entry["matches"]] == visible[:shown]
    assert states(second) == [("indexed", "wiki", "notion:home", "")]


def test_copies_after_many_hidden_ones_still_show(stores: Stores) -> None:
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, False
    hidden = [copy(f"a-{i:03}") for i in range(600)]
    visible = [copy(f"b-{i}") for i in range(3)]
    _mirror_link(stores, visible, hidden)
    [entry] = locate(LINK)
    assert ([m["address"] for m in entry["matches"]], entry["more"]) == (visible, False)
    _mirror_link(stores, visible, [])
    assert locate(LINK) == [entry]


def test_the_stream_closes_once_every_pool_is_full(stores: Stores) -> None:
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, False
    _mirror_link(stores, [copy(f"doc-{i:03}") for i in range(200)], [])
    [entry] = locate(LINK)
    assert (len(entry["matches"]), entry["more"]) == (MATCHES_MAX, True)
    assert stores.streamed == CHECK_BATCH and len(stores.plan.checked) == 1  # type: ignore[union-attr]


def test_a_check_that_fails_leaves_the_stream_at_once(stores: Stores) -> None:
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, False
    hidden = [copy(f"doc-{i:03}") for i in range(300)]
    _mirror_link(stores, [], hidden)
    stores.plan = Plan(fail_at=0)
    with pytest.raises(BackendUnavailableError):
        locate(LINK)
    assert stores.streamed == CHECK_BATCH and stores.reads.count("heads") == 0


def test_a_mirror_pool_that_filled_answers_more_whatever_it_confirms(stores: Stores) -> None:
    """A copy whose newest row no longer stores the link took a pool slot: the copies past
    the pool were never read, so the answer says more may match."""
    stores.sources, stores.mirror = [WIKI, DRIVE], MIRROR
    uris = [copy(f"doc-{i:02}") for i in range(MATCHES_MAX + 1)]
    _mirror_link(stores, uris, [])
    stores.heads[(MIRROR, uris[0])] = head(link="https://example.com/moved")
    [entry] = locate(LINK)
    assert (len(entry["matches"]), entry["more"]) == (MATCHES_MAX, True)


@pytest.mark.parametrize("platform_admin", [False, True])
def test_every_list_a_read_binds_fits_one_parameter(stores: Stores, platform_admin: bool) -> None:
    """20 links, each stored by 501 mirror copies with 120-byte addresses, all admitted:
    each check takes at most `CHECK_BATCH` rows and every bound list fits `FIELD_BYTES`
    (the fakes assert both), and the answer is the one 17 copies a link give."""
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, platform_admin
    stores.listings = {DRIVE_ID: datetime.now(UTC)}
    links = [f"https://example.com/page/{i:02}" for i in range(20)]

    def stored(n: int) -> None:
        rows = [
            {
                "namespace": MIRROR,
                "source_uri": copy(f"{link[-2:]}-{j:03}-" + "x" * 80),
                "source_link": link,
            }
            for link in links
            for j in range(n)
        ]
        stores.mirror_rows = rows
        stores.heads = {
            (MIRROR, r["source_uri"]): head(link=r["source_link"], tags=(f"source-id:{DRIVE_ID}",))
            for r in rows
        }
        stores.plan = Plan(admits={(MIRROR, r["source_uri"]) for r in rows})
        for r in rows[::n]:  # each link's first copy
            stores.hold(r["source_uri"], Holder("sx_1", AT, False))

    stored(501)
    assert all(len(u) >= 120 for _, u in stores.plan.admits)  # type: ignore[union-attr]
    many = locate(*links)
    checks = list(stores.plan.checked)  # type: ignore[union-attr]
    stored(MATCHES_MAX + 1)
    assert locate(*links) == many
    assert [(len(e["matches"]), e["more"]) for e in many] == [(MATCHES_MAX, True)] * 20
    assert (checks == []) is platform_admin


def test_a_call_about_one_source_drops_another_sources_address_and_link_form(
    stores: Stores,
) -> None:
    other = KnowledgeSource(org=ORG, namespace=NS, name="other", kind="notion", source_id="o")
    page = "https://www.notion.so/Page-0123456789abcdef0123456789abcdef"
    stores.sources = [WIKI, other]
    stores.heads = {
        (NS, "notion:theirs"): head(tags=("source:other",)),
        (NS, page): head(tags=("source:other",)),
        (NS, "notion:ours"): head(tags=("source:wiki",)),
    }
    theirs, link, ours = locate("notion:theirs", page, "notion:ours", source="wiki")
    # Each says why it names nothing here, never to give the address it already is.
    for entry in (theirs, link):
        assert entry["matches"] == [] and entry["unrecognised"]["message"] == OTHER_SOURCE_WORDS
    assert states(ours) == [("indexed", "wiki", "notion:ours", "")]
    # Asked about the whole namespace, both answer with their source.
    assert [states(e) for e in locate("notion:theirs", page)] == [
        [("indexed", "other", "notion:theirs", "")],
        [("indexed", "other", page, "")],
    ]


def test_a_call_about_one_source_answers_an_address_in_another_sources_form(stores: Stores) -> None:
    """A copy address under another source's suffix, held in the mirror, and a worker copy
    address of another source: each is that source's, so the call about one source
    answers the other-source words, as for an address held in the namespace, and reads no
    head for them."""
    stores.sources, stores.mirror = [WIKI, DRIVE, TASKS], MIRROR
    mirrored, worker = copy("theirs"), assigned_uri(TASKS_ID, "item-1")
    stores.heads = {(MIRROR, mirrored): head(tags=(f"source-id:{DRIVE_ID}",))}
    for entry in locate(mirrored, worker, source="wiki"):
        assert entry["matches"] == [] and entry["unrecognised"]["message"] == OTHER_SOURCE_WORDS
    assert "heads" not in stores.reads
    stores.listings = {DRIVE_ID: datetime.now(UTC)}
    [whole] = locate(mirrored)
    assert states(whole) == [("indexed", "drive", mirrored, "")]


def test_a_call_about_one_source_names_nothing_of_a_link_of_another_kind(stores: Stores) -> None:
    """The source does not read the link's kind, so the call places none of that kind's
    forms and names no kind: the link answers the words about this source alone, while
    the whole namespace answers the kind no source reads."""
    stores.sources = [WIKI]
    file, chat = locate(FILE, CHAT, source="wiki")
    for entry in (file, chat):
        assert entry["matches"] == [] and entry["unrecognised"] == {
            "state": "unrecognised",
            "message": NOT_IN_SOURCE_WORDS,
            "kinds_not_reading": [],
            "sources_without_pattern": [],
        }
    assert "heads" not in stores.reads  # no form was placed, so no head was asked for
    whole_file, whole_chat = locate(FILE, CHAT)
    assert states(whole_file)[0][:3] == ("not_seen", "", FILE)
    assert whole_chat["unrecognised"]["kinds_not_reading"] == ["slack"]


def test_every_read_is_a_decision_read(stores: Stores) -> None:
    """Each read decides a match or its state, the copy stream included: a row the query
    condition cache skipped would drop a copy from the answer."""
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, False
    _mirror_link(stores, [copy("doc")], [])
    stores.heads[(NS, "notion:live")] = head(tags=("source:wiki",))
    locate(LINK, "notion:live")
    assert {"sources", "link_copies", "by_link", "heads", "label", "holders", "exclusions"} <= set(
        stores.reads
    )
    assert stores.undecided == set()


def test_every_read_carries_the_tag_the_transport_bound(stores: Stores) -> None:
    """The stream and each access check tag their own statements; every other read keeps
    the call's tag, so it joins the call's ledger row."""
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, False
    _mirror_link(stores, [copy("doc")], [])
    stores.heads[(MIRROR, copy("placed"))] = head()  # an address `_admit` checks
    stores.plan.admits.add((MIRROR, copy("placed")))  # type: ignore[union-attr]
    by_link, placed = locate(LINK, copy("placed"))
    assert states(by_link) == [("indexed", "drive", copy("doc"), "")]
    assert states(placed) == [("indexed", "drive", copy("placed"), "")]
    assert len(stores.plan.checked) == 2  # type: ignore[union-attr]
    assert "holders" in stores.reads and set(stores.tags) == {CALL_TAG}


@pytest.mark.parametrize(
    "cut",
    [
        ValueError("invalid candidate row"),
        # A streamed body that breaks once the response has opened: the driver raises its
        # HTTP library's error unwrapped, neither a ClickHouse error nor an OSError.
        aiohttp.ClientPayloadError("Response payload is not completed"),
    ],
)
def test_a_mirror_stream_cut_or_garbled_answers_503(stores: Stores, cut: Exception) -> None:
    stores.sources, stores.mirror = [WIKI, DRIVE], MIRROR
    _mirror_link(stores, [copy("doc")], [])
    stores.cut = cut
    with pytest.raises(BackendUnavailableError):
        locate(LINK)
    assert "heads" not in stores.reads


def test_a_link_a_proven_pattern_reads_names_the_sources_copy_of_its_id(stores: Stores) -> None:
    """Before its pattern is proven, the stored link answers the copy that stores it, and a
    link to a page no copy stores, held or not, answers `unrecognised` naming the source
    whose spec reads no pattern. Once the pattern's fixture check passed, the stored link
    still answers the one copy, the unheld page `not_seen` at its copy address, and the
    kept-out page `excluded` with `person`, its entry and its copy address."""
    src = pages()
    stores.sources = [WIKI, src]
    stored, unheld, kept = (f"https://pages.example.com/p/{i}" for i in ("one", "two", "three"))
    copies = {link: copy_uri(src, link.rsplit("/", 1)[1]) for link in (stored, unheld, kept)}
    tags = ("source:pages", f"source-id:{PAGES_ID}")
    stores.by_link = [(copies[stored], stored)]
    stores.heads = {(NS, copies[stored]): head(link=stored, tags=tags)}
    stores.hold(copies[kept], Holder("sx_8", AT, True))

    for unproven in ({}, declared(passed=False)):
        stores.details = {"pages": unproven}
        found, two, three = locate(stored, unheld, kept)
        assert states(found) == [("indexed", "pages", copies[stored], "")]
        for entry in (two, three):
            assert entry["matches"] == [] and entry["unrecognised"] == {
                "state": "unrecognised",
                "message": UNRECOGNISED_WORDS,
                "kinds_not_reading": [],
                "sources_without_pattern": ["pages"],
            }

    stores.details = {"pages": declared(passed=True)}
    found, two, three, other = locate(stored, unheld, kept, "https://example.com/elsewhere")
    assert [states(e) for e in (found, two, three)] == [
        [("indexed", "pages", copies[stored], "")],
        [("not_seen", "pages", copies[unheld], "not_listed")],
        [("excluded", "pages", copies[kept], "person")],
    ]
    assert [h["entry_id"] for h in three["matches"][0]["holders"]] == ["sx_8"]
    assert other["unrecognised"]["sources_without_pattern"] == []


def test_a_mirrored_sources_pattern_places_its_suffixed_copy_read_per_item(stores: Stores) -> None:
    """A source that keeps its copies in the mirror stores the copy of the id under its
    suffix: an admin the check admits is told its state there, one it does not admit the
    listing state alone, whether or not the copy is stored."""
    src = pages(access="mirrored")
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, src], MIRROR, False
    stores.details = {"pages": declared(passed=True)}
    held, never = "https://pages.example.com/p/held", "https://pages.example.com/p/never"
    stored = copy_uri(src, "held")
    assert stored == f"{assigned_uri(PAGES_ID, 'held')}#{PAGES_ID}"
    stores.heads = {(MIRROR, stored): head(link=held, tags=(f"source-id:{PAGES_ID}",))}
    stores.plan = Plan(admits={(MIRROR, stored)}, sources=(PAGES_ID,))
    [shown] = locate(held)
    assert states(shown) == [("indexed", "pages", stored, "")]
    stores.plan = Plan(sources=(PAGES_ID,))
    hidden = locate(held, never)
    assert hidden[0]["matches"] == hidden[1]["matches"] != []
    assert [(m["source"], m["state"], m["address"]) for m in hidden[0]["matches"]] == [
        ("pages", "", "")
    ]


def test_a_link_a_link_form_and_another_sources_pattern_read_answers_both(
    stores: Stores,
) -> None:
    """One link names a page store's document by its link form and an assigned source's
    copy by that source's approved pattern on the same host: the indexed page and the copy
    a person erasure keeps out whole each answer with their source and address, the link
    form's first, and `resolve_entry` gives both addresses, so a caller can tell the link
    names two documents."""
    src = pages()
    stores.sources = [WIKI, src]
    stores.details = {"pages": declared(passed=True, pattern="https://acme.notion.site/{id}")}
    page_id = "Roadmap-0123456789abcdef0123456789abcdef"
    link, kept = f"https://acme.notion.site/{page_id}", copy_uri(src, page_id)
    stores.heads = {(NS, link): head(tags=("source:wiki",))}
    stores.hold(kept, Holder("sx_11", AT, True))
    [entry] = locate(link)
    assert states(entry) == [
        ("indexed", "wiki", link, ""),
        ("excluded", "pages", kept, "person"),
    ]
    assert [h["entry_id"] for h in entry["matches"][1]["holders"]] == ["sx_11"]
    resolved = resolve_one(link)
    assert resolved.addresses == (("wiki", link), ("pages", kept))
    assert (resolved.unrecognised, resolved.listing_only) == ("", ())


def test_a_copy_whose_link_a_pattern_places_in_another_copy_answers_as_that_copy(
    stores: Stores,
) -> None:
    """A mirrored source's copy X stores a link its approved pattern reads as copy Y's: an
    admin the check admits to neither is told Y's source and listing state alone, the same
    bytes as when X is not stored, and X reaches no read past the check."""
    src = pages(access="mirrored")
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, src], MIRROR, False
    stores.details = {"pages": declared(passed=True)}
    stores.plan = Plan(sources=(PAGES_ID,))
    link, x = "https://pages.example.com/p/y", copy_uri(src, "x")
    [alone] = locate(link)
    stores.heads = {(MIRROR, x): head(link=link, tags=(f"source-id:{PAGES_ID}",))}
    stores.mirror_rows = [{"namespace": MIRROR, "source_uri": x, "source_link": link}]
    stores.asked.clear()
    [held] = locate(link)
    assert held == alone
    assert [(m["source"], m["state"], m["address"]) for m in held["matches"]] == [("pages", "", "")]
    assert stores.plan.checked == [[(MIRROR, x)]]
    for read in ("heads", "holders", "unread"):
        assert x not in stores.asked.get(read, set()), read


def test_a_code_hosts_issue_link_names_its_issues_address(stores: Stores) -> None:
    """An issue that an entry keeps out, that the source's exclusion list holds or that its
    listing left unread has no row that stores the link: its issue address answers each,
    and an issue nothing holds answers `not_seen` there."""
    issues_id = "66666666-6666-4666-8666-666666666666"
    tracker = KnowledgeSource(
        org=ORG, namespace=NS, name="issues", kind="github", source_id=issues_id
    )
    stores.sources = [WIKI, tracker]
    link = "https://github.com/Acme/Widgets/issues/{}".format
    address = "github://acme/widgets/issues/{}".format
    stores.hold(address(1), Holder("sx_10", AT, True))
    excluded = encode([Exclusion(address(2), "Issue 2", "")])
    stores.exclusions = {"issues": StoredList(issues_id, excluded)}
    stores.unread = [
        {
            "namespace": NS,
            "source_id": issues_id,
            "reason": "ignored_label",
            "rule_id": "label:wontfix",
            "address": address(3),
            "item_key": "",
            "item_private": False,
            "seen_at": AT,
        }
    ]
    kept, listed, unread, free = locate(link(1), link(2), link(3), f"{link(4)}#issuecomment-9")
    assert [states(e) for e in (kept, listed, unread, free)] == [
        [("excluded", "issues", address(1), "person")],
        [("excluded", "issues", address(2), "excluded")],
        [("excluded", "issues", address(3), "ignored_label")],
        [("not_seen", "issues", address(4), "not_listed")],
    ]
    # A pull request's link names its own address first, since the two share numbers.
    stores.heads = {(NS, "github://acme/widgets/pull/5"): head(tags=("source:issues",))}
    [pull] = locate("https://github.com/acme/widgets/pull/5/files")
    assert states(pull) == [("indexed", "issues", "github://acme/widgets/pull/5", "")]


def test_a_document_withheld_under_its_deletion_clock_answers_withheld(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native source whose admin chose withhold, its deletion clock past its bound:
    reads leave its live documents out, so they answer `withheld` with the clock's name,
    read by the test search and fetch apply, once a call for a document its link and its
    address both name. Withhold cards or clocks that were not read answer 503, never
    `indexed`."""
    stores.heads = {
        (NS, "notion:live"): head(link=LINK, tags=("source:wiki",)),
        (NS, "notion:gone"): head(deleted=True, tags=("source:wiki",)),
    }
    stores.by_link = [("notion:live", LINK)]
    tags_read: list[list[str]] = []

    def withholding(native: Withheld) -> None:
        """The native part of what reads leave out now, as the withhold cards give it."""

        async def answer(org: str, namespaces: Any, ch: Any) -> Withheld:
            return native

        monkeypatch.setattr(app.copy_freshness, "_native", answer)

    async def tags_of(org: str, namespace: str, uris: Any, **_: Any) -> dict[str, list[str]]:
        tags_read.append(sorted(uris))
        return {u: list(h.tags) for (ns, u), h in stores.heads.items() if ns == namespace}

    monkeypatch.setattr(app.copy_freshness.documents, "tags_of", tags_of)
    withholding(Withheld(org=ORG, tagged=frozenset({(NS, "source:wiki")})))
    live, gone = locate("notion:live", "notion:gone")
    assert states(live) == [("withheld", "wiki", "notion:live", "deletion")]
    assert states(gone) == [("retired", "wiki", "notion:gone", "")]
    tags_read.clear()
    by_link, by_address = locate(LINK, "notion:live")
    assert by_link["matches"] == [] and states(by_address) == states(live)
    assert tags_read == [["notion:live"]]
    unread = frozenset({NS})
    for held in (Withheld(org=ORG, unread_native=unread), Withheld(org=ORG, unread_clocks=unread)):
        withholding(held)
        with pytest.raises(BackendUnavailableError):
            locate("notion:live")


def test_a_mirror_copy_past_its_recheck_age_is_not_admitted(stores: Stores) -> None:
    """Only a live recheck of its source serves such a copy, and locate asks none: the
    copy answers its listing state alone by its address, and its stored link adds
    nothing."""
    stores.sources, stores.mirror, stores.platform_admin = [WIKI, DRIVE], MIRROR, False
    fresh, aged = copy("fresh"), copy("aged")
    _mirror_link(stores, [fresh, aged], [])
    stores.plan.aged = {(MIRROR, aged)}  # type: ignore[union-attr]
    by_link, by_fresh, by_aged = locate(LINK, fresh, aged)
    assert states(by_link) == [("indexed", "drive", fresh, "")]
    assert states(by_fresh) == [("indexed", "drive", fresh, "")]
    assert [(m["source"], m["state"], m["address"]) for m in by_aged["matches"]] == [
        ("drive", "", "")
    ]
