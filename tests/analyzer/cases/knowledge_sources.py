"""Checked source metadata, discovery and exact-identity read statements, the item
link reads and a decision's lineage erase, a writer's read-back of its own rows at an end
and a source's board state, the decisions holding a lineage link to a purged one, the
reads of field-class masking, the one-column card reads, the decision mining worker's
reads and budget, the candidate reads of a `not_linked` filter, a page of the samples an
extractor audit's counts judge, and the reads of an upstream tenant's registrations: the
org's sources of a kind that hold their own credential, and the count of the items two
sources' copies share."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any
from unittest.mock import patch

from server.auth.context import collections_where
from server.core import pg
from server.core.label_scope import LabelScope
from server.core.principals import COLLECTION_PREFIX
from server.core.tag_sql import TagFilter
from server.erasure.store import census
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.app import copy_freshness
from server.knowledge.app.item_links_read import LinkScope, StrongOnly, authority_terms
from server.knowledge.app.search import HybridSearchQuery, _common_where
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain.addresses import decision_address
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.docset import DocSetFilter
from server.knowledge.domain.item_links import LINEAGE_ASSERTER, LinkPosition, OwnedKey
from server.knowledge.domain.serving import Serving
from server.knowledge.store import (
    catalog,
    decision_mining,
    discussion_turns,
    document_facets,
    documents,
    facet_query,
    field_classes,
    group_members,
    item_links,
    link_audits,
    mining_spend,
    org_lists,
    presenters,
    slack_removals,
    source_access,
    source_boards,
    source_candidates,
    source_documents,
    source_passes,
    sources,
)
from tests.analyzer.cases._common import MODEL, NS, ORG, SMALL_VEC, rows_by_substring
from tests.analyzer.corpus import Case, RecordingCH

_MIRROR = "acl-" + "a" * 24
_SOURCE = "00000000-0000-0000-0000-000000000001"
_PUBLIC_URI = "doc://a"
_URI = _PUBLIC_URI + "#" + _SOURCE
_CHUNK = (_MIRROR, _URI, 0, 10, 1)
_DATED = datetime(2026, 1, 1)


async def _access(ch: RecordingCH, _c: dict[str, Any]) -> None:
    await source_access.active_sources(ORG, [NS], ch=ch)
    # A reader's plan reads the observed sources with the mirrored ones.
    await source_access.active_sources(ORG, [NS], observed=True, ch=ch)
    await source_access.holds_active_sources(ORG, [NS], observed=True, ch=ch)
    await source_access.listings(ORG, [(_MIRROR, _SOURCE)], ch=ch)
    await source_access.metadata(ORG, [(_MIRROR, _URI)], ch=ch)
    await source_access.group_members(
        ORG, [(_MIRROR, _SOURCE, "group"), (_MIRROR, _SOURCE, "")], frozenset({"a@b.c"}), ch=ch
    )
    # An audience admission's dry run: a bound group's members up to the most a binding
    # admits, and the distinct lists of the source's copies.
    await source_access.group_member_lists(ORG, [(_MIRROR, _SOURCE, "group")], most=50, ch=ch)
    await source_access.distinct_lists(ORG, _MIRROR, _SOURCE, most=5_000, ch=ch)
    # A read under a bound audience: the lists of a binding's conversation's copies.
    await source_access.conversation_lists(ORG, _MIRROR, _SOURCE, "slack://T1/C1/", ch=ch)
    # The sources of the org's collections, which a user erasure's status examines.
    await sources.collection_sources(ORG, hidden=[NS], limit=1001, ch=ch)
    # The sources that map a bot's identity labels: by label alone, as the bots listing
    # reads them, and with each whole mapping, as a reader takes it.
    scope, scope_params = collections_where([COLLECTION_PREFIX + "research"])
    for with_principals in (False, True):
        await sources.reads_as_rows(
            ORG,
            ["support"],
            hidden=[NS],
            scope=scope,
            scope_params=scope_params,
            limit=1001,
            with_principals=with_principals,
            ch=ch,
        )


async def _field_classes(ch: RecordingCH, _c: dict[str, Any]) -> None:
    await field_classes.declarations(ORG, ch=ch)
    await field_classes.item_values(ORG, [(NS, _URI)], [(NS, "customer")], limit=1001, ch=ch)


async def _card_columns(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """A source card's grade, and whether its source's documents are produced from Loom
    reads, which a put of a table or push source reads."""
    await catalog.card_authority(ORG, NS, "notes", _SOURCE, ch=ch)
    await catalog.card_derived(ORG, NS, "notes", _SOURCE, ch=ch)


async def _identity_groups(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """An identity turn's statements on a source's memberships: whether it holds its
    over-cap row, the groups a whole turn retires, and the readers past the cap."""
    await group_members.holds_cap(ORG, _MIRROR, _SOURCE, ch=ch)
    await group_members.older_than(ORG, _MIRROR, _SOURCE, _DATED, limit=1000, ch=ch)
    await group_members.over_cap_members(ORG, _MIRROR, _SOURCE, cap=2000, bound=20_001, ch=ch)


async def _chunks(ch: RecordingCH, c: dict[str, Any]) -> None:
    await source_candidates.chunks(ORG, MODEL, [_CHUNK], ch=ch, embedded_only=c["embedded_only"])
    await source_candidates.chunk_keys(ORG, MODEL, [_CHUNK])


async def _candidates(ch: RecordingCH, c: dict[str, Any]) -> None:
    query = HybridSearchQuery(
        org=ORG,
        namespaces=(_MIRROR,),
        embedding_model=MODEL,
        query_vec=SMALL_VEC,
        top_k=10,
        tokens=["deploy"],
        keys=["deploy_window"],
        # A search narrowed by every tag and by the document's date.
        tags=["team"] if c["filtered"] else [],
        tags_every=c["filtered"],
        dated=DateRange(_DATED, _DATED) if c["filtered"] else None,
    )
    where, params = await _common_where(query)
    where.append("hasAny(tags, {source_tags:Array(String)})")
    params.update(source_tags=["source-id:" + _SOURCE], toks=query.tokens, keys=query.keys)
    coarse = ["owner:reader"] if c["coarse"] else None
    # An observed source's copies, which hold no access keys, pass the coarse filter by tag.
    tags = ["source-id:" + _SOURCE] if c["coarse"] == "observed" else []
    sql, bound = source_candidates.statement(
        where, params, leg=c["leg"], access_keys=coarse, observed_tags=tags
    )
    await ch.query_all(sql, bound)
    if c["leg"] == "recent":
        # A later page of a search ordered by date continues from its cursor's position.
        sql, bound = source_candidates.statement(
            where,
            params,
            leg="recent",
            access_keys=coarse,
            observed_tags=tags,
            after=(_DATED, NS, _PUBLIC_URI, 1),
        )
        await ch.query_all(sql, bound)


async def _documents(_ch: RecordingCH, c: dict[str, Any]) -> None:
    await source_documents.title_projection(ORG, _MIRROR, _URI, 10, 1)
    await source_documents.list_projection(ORG, _MIRROR, _URI, 10, 1)
    await source_documents.contents(ORG, _MIRROR, _URI, 10, 1)
    await source_documents.ordinary_families(
        ORG, [(NS, _PUBLIC_URI)], include_superseded=c["include_superseded"]
    )


async def _discovery(ch: RecordingCH, c: dict[str, Any]) -> None:
    # Capture the real builders at their stream adapter; the recorder has no raw_stream.
    @asynccontextmanager
    async def capture(
        sql: str, params: dict[str, Any]
    ) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        recorded = await ch.query_all(sql, params)

        async def rows() -> AsyncIterator[dict[str, Any]]:
            for row in recorded:
                yield row

        yield rows()

    with patch.object(source_documents, "candidates", capture):
        async with source_documents.list_candidates(
            ORG,
            {(_MIRROR, _SOURCE): NS},
            ["owner:reader"] if c["coarse"] else None,
            ["source-id:" + _SOURCE] if c["coarse"] == "observed" else (),
        ) as rows:
            async for _ in rows:
                pass
        async with source_documents.chunk_candidates(ORG, _MIRROR, _URI, MODEL) as rows:
            async for _ in rows:
                pass


async def _chunk_count(_ch: RecordingCH, c: dict[str, Any]) -> None:
    # Both branches issue CH SQL; the served-version branch does not read a PG head.
    served = c["served_version"]
    with patch.object(pg, "enabled", return_value=served):
        await source_documents.list_chunk_count(
            ORG, _MIRROR, _URI, 1, Serving(False, 1, 1, 10) if served else None
        )


async def _history(ch: RecordingCH, c: dict[str, Any]) -> None:
    kind = "notion"
    account = ["8f14e45f-ceea-467f-a0e6-2b1f3c9d0a11"]
    await sources.worker_restore_inventory(ch=ch)
    await sources.worker_account_sources(ORG, account, ch=ch)
    await sources.erase_worker_accounts(ORG, NS, account, ch=ch)
    await census.worker_account_residue(ORG, account, ch=ch)
    await sources.worker_history_owners(org=ORG, ch=ch)
    await sources.worker_history_owners(ch=ch)
    await sources.connected_history(ch=ch)
    await sources.connected_history(owner=(ORG, "reader", kind), ch=ch)
    await sources.connected_owner_namespaces(ORG, "reader", kind, ch=ch)
    await sources.erase_connected_owner(ORG, NS, "reader", kind, ch=ch)
    await census.connected_source_residue(ORG, NS, "reader", kind, ch=ch)
    for before in (None, 300):
        await sources.worker_owner_namespaces(ORG, "reader", before=before, ch=ch)
        await sources.erase_worker_owner(ORG, NS, "reader", before=before, ch=ch)
        await census.worker_source_residue(ORG, "reader", before=before, ch=ch)
    await census.connected_restore_residue(ch=ch)


async def _slack_removals(ch: RecordingCH, c: dict[str, Any]) -> None:
    # The retention-returns probe's days, from the start of a round and after its cursor.
    for after in (("", date(1970, 1, 1)), ("C0123ABCD", date(2026, 11, 3))):
        await slack_removals.retention_removed_days(ORG, NS, "eng-slack", after=after, ch=ch)


async def _mentions(ch: RecordingCH, c: dict[str, Any]) -> None:
    # Two ends exercise the settings on each side of the union.
    await item_links.mention_examples(ORG, [1, 2], [NS], per_key=2, ch=ch)


async def _leaves(ch: RecordingCH, c: dict[str, Any]) -> None:
    await org_lists.leaves(1, MODEL, 1, [1, 2], from_sums=False, client=ch)


async def _links(ch: RecordingCH, c: dict[str, Any]) -> None:
    # A walk's end read: live now or as of a time, holding then or not, by relation or
    # direction, from a key's start and past a position, under the authority rule every
    # read sends (the decision relations' term, then the downgrade rule).
    at = _DATED if c["as_of"] else None
    scope = LinkScope(
        ORG,
        (NS,),
        0,
        ReadPlan(ORG),
        (),
        LabelScope(targets=(NS,)),
        StrongOnly(frozenset({(NS, "extractor:a")})),
    )
    terms = authority_terms(scope, "strong")
    await item_links.end_rows(
        ORG,
        [1, 2],
        [NS],
        pairs=[("cites", "out")] if c["pairs"] else [],
        direction="out",
        terms=terms,
        after={2: LinkPosition(0, 0, "cites", 1, 3)},
        per_end=11,
        at=at,
        valid_at=at,
        ch=ch,
    )
    # The mention reads of entity addresses: from the keys' start and past a row, of every
    # key at once and of each key on its own arm.
    row = item_links.MentionRow(NS, _PUBLIC_URI, 1, 3, "stated:text")
    for after in (None, row):
        await item_links.mention_ends(ORG, [1, 2], [NS], limit=11, after=after, ch=ch)
    for past in ({}, {2: row}):
        await item_links.mention_examples(ORG, [1, 2], [NS], per_key=3, after=past, ch=ch)
    await item_links.alias_rows(ORG, [1], [NS], ch=ch)
    await item_links.owned_alias_addresses(ORG, {(NS, _PUBLIC_URI): [_PUBLIC_URI]}, ch=ch)
    # a decision's lineage erase deletes every version of the keys its set no longer keeps
    decision = decision_address(NS, "decision:" + "a" * 32)
    await item_links.delete_owned_keys(
        ORG, NS, decision, [OwnedKey(LINEAGE_ASSERTER, "revises", 1, 2)], ch=ch
    )
    # a writer outside the derive reads its own owners' derivation records back, and counts them
    await item_links.derivations_by_prefix(ORG, NS, "code:closing/", ch=ch)
    await item_links.derivation_totals(ORG, NS, "code:closing/", ["closing=0f"], ch=ch)
    # a document relabelled in place writes its record again under the new label
    await item_links.relabel_record(
        ORG, NS, _PUBLIC_URI, label_set_id=7, reach_removed=["ops#5:public"], now_ns=1, ch=ch
    )


async def _witness_candidates(ch: RecordingCH, c: dict[str, Any]) -> None:
    """A `not_linked` filter's candidate reads. A page of the namespaces searched, from the
    start and past a key by a page of one, under each filter a document row answers and
    the withhold the legs take ahead of them (`Withheld.ahead_of_legs`): a source past the
    bound and, with `native`, a native source withheld and a namespace whose withhold
    cards were not read, whose held addresses the statement leaves out. Then a page of a
    mirror under the terms of a mirror's discovery statements and the mirror's withhold,
    which leaves nothing out."""
    held = copy_freshness.Withheld(
        pairs=frozenset({(NS, _SOURCE)}),
        org=ORG,
        tagged=frozenset({(NS, "source:wiki")}) if c["native"] else frozenset(),
        unread_native=frozenset({NS}) if c["native"] else frozenset(),
    )
    searched = item_links.CandidateFilter(
        (NS,),
        source_homes=((NS, "source:wiki"),),
        tags=TagFilter(("team",), "exact_any"),
        uri_prefixes=("manual/",),
        dated=DateRange(_DATED, _DATED),
        created=DateRange(_DATED, _DATED),
        created_kinds=("recording",),
    )
    exclude = held.ahead_of_legs().sql
    for after, n in ((("", ""), 1000), ((NS, _PUBLIC_URI), 1)):
        await item_links.witness_candidates(ORG, searched, after=after, n=n, exclude=exclude, ch=ch)
    mirrors = item_links.CandidateFilter(
        (_MIRROR,),
        source_tags=("source-id:" + _SOURCE,),
        access_keys=("owner:reader",),
        observed_tags=("source-id:" + _SOURCE,),
    )
    mirror_held = copy_freshness.Withheld().ahead_of_legs().sql
    await item_links.witness_candidates(
        ORG, mirrors, after=("", ""), n=1000, exclude=mirror_held, ch=ch
    )


async def _passes(ch: RecordingCH, _c: dict[str, Any]) -> None:
    # A page's last good passes and its write rate, in its namespace and a mirror.
    await source_passes.last_good(ORG, [NS, _MIRROR], [_SOURCE], _DATED, ch=ch)
    await source_passes.written_since(ORG, [NS, _MIRROR], [_SOURCE], _DATED, ch=ch)


async def _owned_ends(ch: RecordingCH, _c: dict[str, Any]) -> None:
    # A board listing's read-back of its own rows at the board, then the source's state.
    await item_links.owned_end_rows(
        ORG,
        NS,
        ["github://acme/projects/7"],
        relation="member_of",
        direction="in",
        prefixes=["board:widgets/acme/7"],
        authority="strong",
        limit=100,
        ch=ch,
    )
    await source_boards.read(ORG, NS, "widgets", _SOURCE, ch=ch)


async def _holders(ch: RecordingCH, _c: dict[str, Any]) -> None:
    # A decision purge's read of the decisions in every namespace whose lineage holds a
    # scope link to the decision it removes.
    await item_links.holders_at(
        ORG,
        decision_address(NS, "decision:" + "a" * 32),
        relations=("restates", "revises"),
        asserter=LINEAGE_ASSERTER,
        limit=100,
        ch=ch,
    )


async def _mining(ch: RecordingCH, c: dict[str, Any]) -> None:
    # The decision mining worker's discovery, its ripe batch, the list's counts and the
    # held documents' gauge.
    namespaces = [NS] if c["homes"] else None
    await documents.written_since(ORG, 1, limit=100, namespaces=namespaces, ch=ch)
    await documents.mining_heads(ORG, NS, [_PUBLIC_URI], searchable=c["homes"], ch=ch)
    await discussion_turns.last_said(ORG, [(NS, _PUBLIC_URI, 1)], ch=ch)
    await decision_mining.rows_of(ORG, [(_SOURCE, NS, _PUBLIC_URI)], ch=ch)
    await decision_mining.ripe_batch(ORG, [_SOURCE], _DATED, 20, ch=ch)
    await decision_mining.counts(ORG, [_SOURCE], ch=ch)
    await decision_mining.held_counts([(ORG, _SOURCE)], ch=ch)
    # A namespace's uploads as a source: the namespaces that mine them, a page of their
    # backfill, and the namespaces of the uploads ids a spend summary names.
    await namespaces_repo.mining_uploads(ch=ch)
    await sources.upload_addresses(ORG, NS, _PUBLIC_URI, 1000, ch=ch)
    await decision_mining.namespaces_of(ORG, [_SOURCE], ch=ch)


async def _mining_budget(ch: RecordingCH, _c: dict[str, Any]) -> None:
    # A source's daily mining budget: the day's spend, the rows a spent budget queues, the
    # rows a changed selection reopens and the counts of the queued ones; and the rows a
    # mining of another link scope asks to compare a decision again.
    await mining_spend.for_day(ORG, [(NS, _SOURCE)], _DATED.date(), ch=ch)
    await mining_spend.add(ORG, NS, _SOURCE, _DATED.date(), {mining_spend.MINING: (0.5, 1)}, ch=ch)
    await decision_mining.queue_ripe(ORG, _SOURCE, _DATED, "budget", 1, ch=ch)
    await decision_mining.reopen(ORG, _SOURCE, ["not_selected", "excluded"], 1, ch=ch)
    await decision_mining.queued_counts(ORG, [_SOURCE], ch=ch)
    await decision_mining.ask_compare(ORG, NS, [(NS, _PUBLIC_URI, "decision:0a1b")], 1, ch=ch)


async def _document_count(ch: RecordingCH, c: dict[str, Any]) -> None:
    mirrors = c["mirrors"]
    query = HybridSearchQuery(
        org=ORG,
        namespaces=(NS, _MIRROR) if mirrors else (NS,),
        embedding_model=MODEL,
        query_vec=[],
        top_k=1,
        uri_prefixes=["manual/"] if c["filtered"] else [],
        docset=DocSetFilter(contains="deploy" if c["filtered"] else None),
    )
    where, params = await _common_where(query)
    if mirrors:
        where.append(document_facets.admission_sql())
        params.update(
            mirrors=[_MIRROR],
            admitted=[(_MIRROR, _SOURCE, 1)],
            home_from=[f"{_MIRROR}#{_SOURCE}"],
            home_to=[NS],
        )
    sql = facet_query.document_count(where, mirrors=mirrors, has_prefix=bool(query.uri_prefixes))
    await facet_query.run(sql, params, mirrors=mirrors, ch=ch)


async def _overlap(ch: RecordingCH, _c: dict[str, Any]) -> None:
    await sources.shared_sources_of(ORG, ("notion", "linear"), ch=ch)
    # A mirrored source's copies, addressed past the item, against a namespace source's.
    await documents.shared_items(
        ORG,
        documents.CopySet(_MIRROR, "source-id:" + _SOURCE, "#" + _SOURCE),
        documents.CopySet(NS, "source:handbook", ""),
        ch=ch,
    )
    # A consolidation's count of the items a copy set holds.
    await documents.held_items(ORG, documents.CopySet(NS, "source:handbook", ""), ch=ch)


async def _item_pages(ch: RecordingCH, _c: dict[str, Any]) -> None:
    # A page of one copy set's items, then the other's copies at their addresses.
    own = documents.CopySet(NS, "source:handbook", "")
    other = documents.CopySet(_MIRROR, "source-id:" + _SOURCE, "#" + _SOURCE)
    await documents.item_addresses(ORG, own, other, after="", limit=1000, ch=ch)


async def _acknowledged(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The acknowledged collection-wide sources a grant's check reads at and under the
    granted namespace."""
    await sources.acknowledged_in(ORG, [NS, "col-a/handbook"], ch=ch)


async def _audit_counts(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """A page of the samples an extractor audit's counts judge, after the last id of the
    page before."""
    audit = (ORG, NS, "tickets", "ticket_refs", 2)
    await link_audits.counted_samples(*audit, after="00000000000000a1", limit=2_000, ch=ch)


async def _copy_titles(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """The titles of a source's copies by item id, which a source's exposure reads."""
    await sources.copy_titles(ORG, NS, "src:wiki", ["p1", "p2"], ch=ch)


async def _presenters(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """A person's present to an observed source: the org's observed sources the list
    reads, the person's own row, the count against the cap, the row written, and the
    delete of the source's rows when it is removed."""
    await sources.active_with_access(ORG, "observed", ch=ch)
    await presenters.own_rows(ORG, [_SOURCE], ["reader@example.com"], ch=ch)
    await presenters.joined_count(ORG, _SOURCE, besides="reader@example.com", ch=ch)
    # A bot's read under a group audience: the presenter rows of the group's members.
    await presenters.people_rows(ORG, _SOURCE, ["reader@example.com"], ch=ch)
    row = presenters.presenter_row(
        ORG,
        NS,
        _SOURCE,
        "reader@example.com",
        connection_id="conn-1",
        consented_at=_DATED,
        notice_version=1,
        version=1,
    )
    await presenters.write([row], ch=ch)
    await presenters.delete_of_source(ORG, _SOURCE, ch=ch)


async def _listing(ch: RecordingCH, _c: dict[str, Any]) -> None:
    """An observed source's listing pass: the source's presenter rows, a listing's rows
    written, the current listings read grouped by address, a listing's dropped
    addresses, the presenter sets read and written under the mirror, the presenter rows'
    tally, and the superseded listings read and deleted."""
    await presenters.source_rows(ORG, _SOURCE, ch=ch)
    listed = presenters.ListingRow(
        ORG, NS, _SOURCE, "reader@example.com", "pass-1", "https://example.com/p", _DATED, _DATED
    )
    await presenters.write_listing([listed], ch=ch)

    # Capture the current listings' statement at its stream adapter; the recorder has no
    # raw_stream.
    async def capture(
        _client: Any, sql: str, params: dict[str, Any], **_: Any
    ) -> AsyncIterator[dict[str, Any]]:
        for row in await ch.query_all(sql, params):
            yield row

    with patch.object(presenters, "stream_rows", capture):
        await presenters.current_addresses(ORG, _SOURCE, ch=ch)
    # An access explanation: which presenters' current listing holds one address.
    await presenters.listing_holders(ORG, _SOURCE, "page/1", ch=ch)
    await presenters.dropped_addresses(
        ORG, _SOURCE, "reader@example.com", before="pass-0", now="pass-1", limit=10, ch=ch
    )
    await presenters.known_sets(ORG, _MIRROR, ["0" * 32], ch=ch)
    await presenters.write_sets(ORG, _MIRROR, {"0" * 32: ["reader@example.com"]}, at=_DATED, ch=ch)
    await presenters.tally(ORG, _SOURCE, fresh_from=_DATED, now=_DATED, besides="x", ch=ch)
    await presenters.delete_superseded(ORG, _SOURCE, before=_DATED, ch=ch)
    # A read of observed copies: which of their sets name the reader.
    await presenters.sets_naming(ORG, [_MIRROR], ["0" * 32], ["reader@example.com"], ch=ch)
    # An audience admission's dry run: which of several people each set names.
    await presenters.sets_holding(ORG, _MIRROR, ["0" * 32], ["reader@example.com"], ch=ch)


def cases() -> list[Case]:
    return [
        Case("decision_mining_reads", decision_mining.__name__, _mining, {"homes": (False, True)}),
        Case("decision_mining_budget", mining_spend.__name__, _mining_budget, {}),
        Case("source_overlap_count", documents.__name__, _overlap, {}),
        Case(
            "consolidation_item_pages",
            documents.__name__,
            _item_pages,
            {},
            rows=rows_by_substring({"ORDER BY source_uri LIMIT": [{"source_uri": "page-1"}]}),
        ),
        Case(
            "document_count",
            facet_query.__name__,
            _document_count,
            {"filtered": (False, True), "mirrors": (False, True)},
        ),
        Case(
            "observed_presenter_statements",
            presenters.__name__,
            _presenters,
            {"storage_authority": ("clickhouse",)},
            rows=rows_by_substring({"SELECT count() AS n": [{"n": 0}]}),
        ),
        Case(
            "observed_listing_statements",
            presenters.__name__,
            _listing,
            {},
            rows=rows_by_substring({"SELECT DISTINCT pass_id": [{"pass_id": "pass-0"}]}),
        ),
        Case("item_link_mentions", item_links.__name__, _mentions, {}),
        Case("org_list_leaves", org_lists.__name__, _leaves, {}),
        Case("item_link_owned_ends", item_links.__name__, _owned_ends, {}),
        Case("item_link_lineage_holders", item_links.__name__, _holders, {}),
        Case("link_audit_counts", link_audits.__name__, _audit_counts, {}),
        Case(
            "item_link_reads",
            item_links.__name__,
            _links,
            {"as_of": (False, True), "pairs": (False, True)},
        ),
        Case(
            "not_linked_candidate_reads",
            item_links.__name__,
            _witness_candidates,
            {"native": (False, True)},
        ),
        Case("slack_retention_removed_days", slack_removals.__name__, _slack_removals, {}),
        Case("source_pass_reads", source_passes.__name__, _passes, {}),
        Case(
            "connected_source_history",
            sources.__name__,
            _history,
            {},
            rows=rows_by_substring({"SELECT count() AS n": [{"n": 0}]}),
        ),
        Case("source_copy_titles", sources.__name__, _copy_titles, {}),
        Case("acknowledged_source_reads", sources.__name__, _acknowledged, {}),
        Case("mirror_access_reads", source_access.__name__, _access, {}),
        Case("field_class_reads", field_classes.__name__, _field_classes, {}),
        Case("source_card_column_reads", catalog.__name__, _card_columns, {}),
        Case(
            "identity_stream_groups",
            group_members.__name__,
            _identity_groups,
            {},
            rows=rows_by_substring({"SELECT count() AS n": [{"n": 0}]}),
        ),
        Case(
            "mirror_chunk_reads",
            source_candidates.__name__,
            _chunks,
            {"embedded_only": (False, True)},
        ),
        Case(
            "mirror_candidate_statements",
            source_candidates.__name__,
            _candidates,
            {
                "leg": ("semantic", "lexical", "keys", "recent"),
                "coarse": (False, True, "observed"),
                "filtered": (False, True),
            },
        ),
        Case(
            "mirror_document_reads",
            source_documents.__name__,
            _documents,
            {"storage_authority": ("clickhouse",), "include_superseded": (False, True)},
        ),
        Case(
            "mirror_document_discovery",
            source_documents.__name__,
            _discovery,
            {"storage_authority": ("clickhouse",), "coarse": (False, True, "observed")},
        ),
        Case(
            "mirror_document_chunk_count",
            source_documents.__name__,
            _chunk_count,
            {"served_version": (False, True)},
            rows=rows_by_substring(
                {"SELECT uniqExact(embedding_model, chunk_idx)": [{"chunk_count": 0}]}
            ),
        ),
    ]
