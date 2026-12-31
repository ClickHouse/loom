"""The `catalog` section of `search.query`: how it ranks the index lines it reads, when it
does not run, the index lines a namespace's cards give, the hits it serves through the
cards a reader is shown (`catalog.cards_for`, over the catalogue tests' faked stores), how
the caller's own reads of them reorder them, and how a parked card is served again."""

from __future__ import annotations

import asyncio
import inspect
import random
import string
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from server.auth import audience_label, reach
from server.core.ch import query_tag as query_tag_of
from server.core.errors import EmbedTimeoutError
from server.core.evidence import card_ref
from server.core.read_envelope import NextCall
from server.knowledge.api.models_catalog import CatalogCard, LiveCardView, LiveOperationView
from server.knowledge.api.models_contract import DeclaredContract
from server.knowledge.app import catalog, catalog_section, conformance
from server.knowledge.app.catalog_section import RankedCard, exact_names, rank, terms
from server.knowledge.domain import catalog_usage
from server.knowledge.domain.catalog_card import (
    INDEX_LINE_MAX,
    card_uri,
    index_item_line,
    index_line,
    rung_text,
)
from server.live.domain.spec import OPERATIONS_MAX
from server.memory.api.models_loom_search import CatalogSearchHit, SearchInput
from server.memory.app.loom_search.plan import seen_refs, served_order
from server.memory.app.loom_search.sections import SearchPlan
from tests.unit._search_plan import plan_of
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_catalog_cards import (
    FOLDERS,
    FOLLOWING,
    M_LIST,
    NOW,
    NS,
    ORG,
    PRIVATE,
    SHARED,
    _ask,
    _clocks,
    _Live,
    _row,
    _source,
    _waiting,
    _World,
)
from tests.unit.test_catalog_cards import _card as _card_of
from tests.unit.test_catalog_cards import world as world  # the fixture
from tests.unit.test_source_conformance import DIGEST, _assigned, _report, _stored


def _card(key: str, *, sim: float | None, lexical: int = 0, exact: bool = False, **o: Any) -> Any:
    fields: dict[str, Any] = {"namespace": NS, "card_type": "source", "card_key": key, "name": key}
    return RankedCard(**(fields | o), similarity=sim, lexical=lexical, exact=exact)


def _keys(ranked: list[RankedCard]) -> list[str]:
    return [c.card_key for c in ranked]


def test_an_exact_name_below_the_floor_comes_first() -> None:
    cards = [_card("near", sim=0.9, lexical=2), _card("named", sim=0.05, exact=True)]
    assert _keys(rank(cards, min_similarity=0.3)) == ["named", "near"]


def test_two_exact_names_keep_namespace_type_and_key_order() -> None:
    cards = [
        _card("b", sim=0.1, exact=True, namespace="z"),
        _card("b", sim=0.1, exact=True, card_type="item", card_key="a/b"),
        _card("a", sim=0.1, exact=True),
    ]
    assert [(c.namespace, c.card_key) for c in rank(cards, min_similarity=0.3)] == [
        (NS, "a/b"),
        (NS, "a"),
        ("z", "b"),
    ]
    assert [c.card_type for c in rank(cards, min_similarity=0.3)][:2] == ["item", "source"]


def test_the_floor_admits_a_card_by_its_similarity_alone() -> None:
    cards = [_card("close", sim=0.29), _card("words", sim=0.1, lexical=5)]
    assert _keys(rank(cards, min_similarity=0.30)) == []
    assert _keys(rank(cards, min_similarity=0.25)) == ["close"]


def test_a_card_scores_by_its_rank_of_similarity_and_of_shared_words() -> None:
    cards = [_card("a", sim=0.8), _card("b", sim=0.7, lexical=3), _card("c", sim=0.6, lexical=1)]
    ranked = rank(cards, min_similarity=0.3)
    assert _keys(ranked) == ["b", "c", "a"]
    k = catalog_section.RRF_K
    assert ranked[0].score == pytest.approx(1 / (k + 2) + 1 / (k + 1))
    assert ranked[1].score == pytest.approx(1 / (k + 3) + 1 / (k + 2))
    assert ranked[2].score == pytest.approx(1 / (k + 1))


def _fixture_cards(pick: random.Random) -> list[RankedCard]:
    """Fifty cards of a namespace: twenty sources, each with an item, and ten more items,
    with a similarity and shared words drawn at random."""
    sources = [f"src-{i:02d}" for i in range(20)]
    cards = [
        _card(name, sim=round(pick.uniform(0.3, 0.95), 3), lexical=pick.randint(0, 3))
        for name in sources
    ]
    for i in range(30):
        source = sources[i % 20]
        item = f"channel:c{i:02d}"
        cards.append(
            _card(
                f"{source}/{item}",
                sim=round(pick.uniform(0.3, 0.95), 3),
                lexical=pick.randint(0, 3),
                card_type="item",
                name=f"topic-{i:02d}",
                item_key=item,
            )
        )
    return cards


def test_a_card_the_query_names_is_first_among_fifty_and_the_order_is_stable() -> None:
    """Fails when a card the query names by its name or key is not the first of fifty
    cards that all reach the floor, or when the same cards rank in another order."""
    pick = random.Random(5)
    cards = _fixture_cards(pick)
    for named in cards:
        marked = [replace(c, exact=c is named) for c in cards]
        assert rank(marked, min_similarity=0.3)[0].card_key == named.card_key
        assert exact_names(named.card_key)[0] == named.card_key
        if named.card_type == "source":  # a word of a longer query names a source alone
            assert named.name in exact_names(f"where is {named.name}")[1]
    first = rank(cards, min_similarity=0.3)
    for _ in range(20):
        assert rank(pick.sample(cards, len(cards)), min_similarity=0.3) == first


def test_a_hit_says_how_it_matched_and_its_ref_names_its_card() -> None:
    named = _card("named", sim=0.1, exact=True, lexical=2)
    assert named.matched_by == ["key"]
    assert _card("near", sim=0.8, lexical=1).matched_by == ["words", "meaning"]
    assert _card("near", sim=0.8).matched_by == ["meaning"]
    refs = {
        _card("a", sim=0.5).ref,
        _card("a", sim=0.9, lexical=3).ref,
    }
    assert len(refs) == 1 and next(iter(refs)).startswith("card:")
    assert _card("a", sim=0.5, namespace="other").ref not in refs
    assert _card("a", sim=0.5, card_type="item").ref not in refs


def test_a_query_names_itself_and_each_of_its_words() -> None:
    assert exact_names("The  zq-Ledger-7f3a?") == (
        "the zq-ledger-7f3a?",
        ["the", "zq-ledger-7f3a"],
    )
    assert terms("Where is the zq-ledger-7f3a, or v2.1?") == [
        "where",
        "the",
        "zq-ledger-7f3a",
        "v2.1",
    ]


def _plan(**over: Any) -> SearchPlan:
    """The plan of a search with `over`, in the order it is served (`served_order`)."""
    input = SearchInput(**({"org": ORG, "namespace": NS, "query": "refund policy"} | over))
    order, applied, listing = served_order(input)
    return replace(plan_of(input), order=order, listing=listing, order_applied=applied)


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"reviewed_only": True}, "filtered_out"),
        ({"contains": "refund"}, "filtered_out"),
        ({"uri_prefix": ["doc://"]}, "filtered_out"),
        ({"tags": ["team:support"]}, "filtered_out"),
        ({"exclude_tags": ["team:support"]}, "filtered_out"),
        ({"since": "2026-01-01T00:00:00Z"}, "filtered_out"),
        ({"order": "recent"}, "order_recent"),
    ],
)
def test_a_request_the_cards_cannot_answer_skips_the_section(
    over: dict[str, Any], reason: str
) -> None:
    leg = catalog_section.CatalogSection().applies(_plan(**over))
    assert leg is not None and (leg.state, leg.reason) == ("skipped", reason)


def test_a_plain_question_runs_the_section() -> None:
    assert catalog_section.CatalogSection().applies(_plan()) is None


def test_a_listing_and_an_order_by_date_skip_the_section() -> None:
    """Fails when the section runs for a query with no word or one ordered by date: it
    ranks by relevance alone."""
    section = catalog_section.CatalogSection()
    listing = section.applies(replace(_plan(), query="   ", listing=True))
    recent = section.applies(replace(_plan(), order="recent"))
    assert listing is not None and (listing.state, listing.reason) == ("skipped", "no_query")
    assert recent is not None and (recent.state, recent.reason) == ("skipped", "order_recent")


def _source_scope(*srcs: Any) -> Any:
    """The scope `build_plan` resolves under a source filter that selects `srcs`, all kept
    in NS."""
    from server.knowledge.app.knowledge_search import SearchScope
    from server.knowledge.app.source_filter import SourceSelection

    return SearchScope((NS,), (), SourceSelection.of(srcs))


async def test_a_source_filter_reads_the_selected_sources_lines_alone(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `sources` or `kinds` skip the section, when the section reads a line of
    a source they do not select, or when it resolves the scope again instead of reading
    the one the plan resolved under them, which holds the namespaces of the selected
    sources alone: a second fan-out and source read per search."""
    from server.knowledge.app import knowledge_search

    monkeypatch.setattr(catalog_section, "bounded_embed", _embedded)
    index.on("similarity", [])
    _lines_held(index, {NS: 2})

    async def resolve_scope(*_args: Any, **_kw: Any) -> Any:
        raise AssertionError("the scope the plan resolved is resolved again")

    monkeypatch.setattr(knowledge_search, "resolve_scope", resolve_scope)
    plan = replace(_plan(sources=["chat"]), source_scope=_source_scope(SHARED))
    assert catalog_section.CatalogSection().applies(plan) is None
    result = await catalog_section.CatalogSection().run(plan)
    assert result.leg.state == "searched"
    [read] = index.statements("similarity")
    assert read.params["sources"] == [SHARED.source_id] and read.params["ns"] == [NS]
    assert "source_id IN {sources:Array(String)}" in read.sql
    # A selection of no source reads no line.
    plan = replace(plan, source_scope=_source_scope())
    assert (await catalog_section.CatalogSection().run(plan)).value == {"results": []}
    assert len(index.statements("similarity")) == 1


def test_a_line_is_short_and_holds_no_figure_its_inputs_do_not() -> None:
    """Fails when a line passes INDEX_LINE_MAX or holds a digit no input gave it: it takes no
    count, so a refresh after a sync writes the same line."""
    assert "documents" not in inspect.signature(index_line).parameters
    pick = random.Random(7)
    letters = string.ascii_letters + " .,"
    for _ in range(200):
        name = "".join(pick.choices(string.ascii_lowercase + "-", k=pick.randint(1, 60)))
        said = "".join(pick.choices(letters, k=pick.randint(0, 500)))
        mode = pick.choice(["index", "live", "none", None])
        line = index_line(name, "gdrive", mode, pick.choice(["live", None]), said)
        item = index_item_line(name, name.upper(), "slack", said)
        for text in (line, item):
            assert len(text) <= INDEX_LINE_MAX
            assert not any(c.isdigit() for c in text)
    long = index_line("handbook", "gdrive", "rolling(28)", "rolling", "Pages. " + "word " * 100)
    assert long == "handbook · gdrive · mode rolling(28) · rolling — Pages."
    assert len(index_line("handbook", "gdrive", None, None, "word " * 100)) <= INDEX_LINE_MAX


def test_a_mirrored_sources_items_get_no_line(world: _World) -> None:
    """Fails when an item of a mirrored source has an index line, or that source's own
    line names one of its items: their names stay in its mirror."""
    world.cards[("chat", SHARED.source_id)] = {
        "description": "Support chat. Every channel the team reads.",
        "item_descriptions": {"channel:a": "Escalations from the help desk."},
    }
    world.cards[("private", PRIVATE.source_id)] = {"description": "Private planning chat."}
    lines = asyncio.run(catalog.index_lines(ORG, NS))
    assert [(line.card_type, line.card_key) for line in lines] == [
        ("source", "chat"),
        ("source", "private"),
        ("item", "chat/channel:a"),
        ("item", "chat/channel:b"),
        ("item", "chat/channel:c"),
    ]
    by_key = {line.card_key: line for line in lines}
    assert by_key["chat"].line.endswith("— Support chat.")
    assert by_key["chat/channel:a"].line == (
        "chat/alpha · slack item — Escalations from the help desk."
    )
    assert by_key["chat/channel:a"].name == "alpha"
    assert "plans" not in by_key["private"].line
    assert by_key["private"].line.endswith("— Private planning chat.")
    # The mirror is never read for the lines.
    assert all(ns == [NS] for ns, _ in world.stats_reads)


def _registrations(count: int, operations: int) -> type[_Live]:
    """A provider of `count` registrations' lines, each followed by its `operations`
    operations' lines, as the live provider gives them."""

    class _Lines(_Live):
        async def index_lines(self, org: str, namespace: str) -> list[catalog.IndexLine]:
            lines = []
            for r in range(count):
                name = f"r{r:02d}"
                lines.append(catalog.IndexLine("registration", name, name, f"{name} · live"))
                lines += [
                    catalog.IndexLine(
                        "operation", f"{name}/op{o}", f"op{o}", "query", item_key=f"op{o}"
                    )
                    for o in range(operations)
                ]
            return lines

    return _Lines


def test_a_providers_card_lines_come_before_every_item_and_operation(world: _World) -> None:
    """Fails when a provider's lines are left out of the namespace's lines, when an
    operation's line comes before a card's own, which the namespace's bound would then
    cut in its place, or when the cards' items and operations do not take lines in turn."""
    catalog.register_provider(_registrations(2, 2)())
    lines = asyncio.run(catalog.index_lines(ORG, NS))
    assert [(line.card_type, line.card_key) for line in lines] == [
        ("source", "chat"),
        ("source", "private"),
        ("registration", "r00"),
        ("registration", "r01"),
        ("item", "chat/channel:a"),
        ("operation", "r00/op0"),
        ("operation", "r01/op0"),
        ("item", "chat/channel:b"),
        ("operation", "r00/op1"),
        ("operation", "r01/op1"),
        ("item", "chat/channel:c"),
    ]


def test_items_that_fill_the_bound_leave_each_registration_its_first_operations(
    world: _World,
) -> None:
    """Document sources give as many item lines as the namespace's bound
    (`catalog_section.INDEX_LINES_MAX`) holds, and a live source gives operation lines
    after them. Fails when the bound cuts every operation's line, so no search finds a
    live operation of the namespace: each card's items and operations take lines in turn,
    and the bound cuts the last ones of each card."""
    per = catalog.INDEX_ITEMS_PER_SOURCE
    docs = [
        replace(FOLDERS, name=f"docs{d}", source_id=f"id-docs{d}")
        for d in range(catalog_section.INDEX_LINES_MAX // per)
    ]
    world.sources[NS] = docs
    world.stats = [
        *(
            _row(d, "item", NS, item_key=f"folder:{i}", item_name=f"f{i:03d}")
            for d in docs
            for i in range(per)
        ),
        *(_clocks(d, NS) for d in docs),
    ]
    catalog.register_provider(_registrations(2, 3)())
    lines = asyncio.run(catalog.index_lines(ORG, NS))
    assert sum(line.card_type == "item" for line in lines) == catalog_section.INDEX_LINES_MAX
    kept = lines[: catalog_section.INDEX_LINES_MAX]
    assert {line.card_key for line in kept if line.card_type == "operation"} == {
        f"r{r:02d}/op{o}" for r in range(2) for o in range(3)
    }
    # Each source loses its last items, as many as another, give or take one.
    shown = Counter(line.card_key.split("/")[0] for line in kept if line.card_type == "item")
    assert len(shown) == len(docs) and max(shown.values()) - min(shown.values()) <= 1
    cut = [line.card_key for line in lines[catalog_section.INDEX_LINES_MAX :]]
    assert all(int(key.rsplit(":", 1)[1]) >= min(shown.values()) for key in cut)


def test_the_namespaces_bound_keeps_every_registrations_own_line(world: _World) -> None:
    """A namespace holding as many live sources as it may, each with as many operations
    as a spec may, gives more lines than the namespace's bound
    (`catalog_section.INDEX_LINES_MAX`). Fails when the lines the bound keeps leave out a
    source's or a registration's own line: then the later registrations lose theirs to
    the earlier ones' operations."""
    from server.settings import settings

    count = settings.live_sources_max_per_namespace
    catalog.register_provider(_registrations(count, OPERATIONS_MAX)())
    lines = asyncio.run(catalog.index_lines(ORG, NS))
    assert len(lines) > catalog_section.INDEX_LINES_MAX
    kept = {(line.card_type, line.card_key) for line in lines[: catalog_section.INDEX_LINES_MAX]}
    own = {("source", "chat"), ("source", "private")}
    own |= {("registration", f"r{r:02d}") for r in range(count)}
    assert own <= kept


def test_the_channels_of_a_source_that_reads_private_channels_get_no_line(
    world: _World,
) -> None:
    """Fails when a Slack source whose private channels every reader of its namespace
    reads gives a channel an index line: list and inspect show its channels to the
    namespace's admins alone, so no hit may name one to another reader. The source's own
    line stays. (A source that reads them for their members is mirrored, whose items get
    no line either.)"""
    world.cards[("chat", SHARED.source_id)] = {"description": "Support chat."}
    reads = replace(SHARED, kind_options={"private_channels": {"access": "namespace"}})
    world.sources[NS] = [reads, PRIVATE]
    lines = asyncio.run(catalog.index_lines(ORG, NS))
    assert [(line.card_type, line.card_key) for line in lines] == [
        ("source", "chat"),
        ("source", "private"),
    ]
    assert lines[0].line.endswith("— Support chat.")


def test_a_waiting_channel_and_a_followed_one_no_description_names_get_no_line(
    world: _World,
) -> None:
    """Fails when a channel waiting for its notice gets a line, which no listing shows as
    an item, or when a channel a source follows gets one while no description names it:
    a listing of several sources counts that channel in a summary line, so whether it is a
    hit would depend on the other cards a search reads."""
    world.stats.append(_waiting(SHARED, NS, "channel:w", NOW - timedelta(hours=1)))
    lines = asyncio.run(catalog.index_lines(ORG, NS))
    assert [line.card_key for line in lines if line.card_type == "item"] == [
        "chat/channel:a",
        "chat/channel:b",
        "chat/channel:c",
    ]
    world.sources[NS] = [FOLLOWING, PRIVATE]
    world.cards[("chat", SHARED.source_id)] = {"item_descriptions": {"channel:c": "Policies."}}
    lines = asyncio.run(catalog.index_lines(ORG, NS))
    assert [line.card_key for line in lines if line.card_type == "item"] == [
        "chat/channel:c",  # followed and described
        "chat/channel:a",  # the source's own channel item
    ]


@pytest.mark.parametrize(
    ("choice", "shown"),
    [
        ("{}", "mode cache · cached"),
        ('{"documents":{"days":null,"name":"none","ttl_s":null}}', "mode none · fetch_only"),
        ('{"documents":{"days":null,"name":"cache","ttl_s":3600}}', "mode cache(600s) · cached"),
    ],
)
def test_a_cards_line_shows_the_mode_and_tier_its_card_shows(
    world: _World, choice: str, shown: str
) -> None:
    """Fails when a line's mode and tier are the source's words alone, not the card's
    contract view (`contract_view`): the rung a namespace admin chose, which the card
    shows, would not reach the line, nor a cache cut to the permission bound."""
    src = replace(_assigned(), org=ORG, namespace=NS)
    world.sources[NS] = [src]
    world.states[(NS, src.name)] = conformance.contract_recorded(
        _stored(_report(listing=("proven", ""), live_ops=("proven", ""))),
        DeclaredContract.model_validate({"lag_bounds": {"permissions_s": 600}}),
        profile_digest=DIGEST,
        done=True,
    )
    world.cards[(src.name, src.source_id)] = {"mode_choices": choice}
    [line] = asyncio.run(catalog.index_lines(ORG, NS))
    card = _card_of(_ask(fields=["mode"]), src.name)
    assert card.mode is not None
    assert f"mode {rung_text(card.mode.computed)} · {card.quality_tier}" == shown
    assert line.line == f"{src.name} · {src.kind} · {shown}"


def test_every_cards_line_comes_before_the_items_a_source_has_past_its_bound(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source's items past INDEX_ITEMS_PER_SOURCE get lines, a described item
    loses its line to one that is not, an item's line comes before a card's own, or one
    source's items all come before another's: the namespace's bound
    (`catalog_section.INDEX_LINES_MAX`) keeps the first lines."""
    world.sources[NS] = [SHARED, FOLDERS, PRIVATE]
    world.stats += [
        _row(FOLDERS, "item", NS, item_key="folder:p", item_name="policies"),
        _row(FOLDERS, "item", NS, item_key="folder:o", item_name="onboarding"),
        _clocks(FOLDERS, NS),
    ]
    monkeypatch.setattr(catalog, "INDEX_ITEMS_PER_SOURCE", 2)
    world.cards[("chat", SHARED.source_id)] = {"item_descriptions": {"channel:c": "Policies."}}
    lines = asyncio.run(catalog.index_lines(ORG, NS))
    assert [(line.card_type, line.card_key) for line in lines] == [
        ("source", "chat"),
        ("source", "handbook"),
        ("source", "private"),
        ("item", "chat/channel:c"),  # described first
        ("item", "handbook/folder:o"),  # onboarding before policies
        ("item", "chat/channel:a"),  # then by name: alpha before beta
        ("item", "handbook/folder:p"),
    ]


@pytest.fixture
def index(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """The index reads, answered by the routes a test adds, each statement recorded."""
    return RecordingCH().install(monkeypatch)


def _rows(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    base = {"namespace": NS, "source_id": "", "item_key": "", "lexical": 0}
    return [base | r for r in rows]


async def test_an_embed_timeout_serves_exact_names_alone_with_no_vector_read(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a query that could not be embedded binds or compares a vector, or
    serves a card it does not name; the leg is then partial with the embed's code."""

    async def timeout(*_args: Any, **_kw: Any) -> Any:
        raise EmbedTimeoutError("the embedding provider did not answer")

    monkeypatch.setattr(catalog_section, "bounded_embed", timeout)
    index.on("lexical FROM", _rows({"card_type": "source", "card_key": "chat", "name": "chat"}))
    hits, failed = await catalog_section.search(ORG, [NS], "chat", top_k=5)
    assert [h.name for h in hits] == ["chat"] and failed == "EMBED_TIMEOUT"
    statements = index.statements("knowledge_catalog_index")
    assert len(statements) == 1
    assert all("cosineDistance" not in s.sql and "q" not in s.params for s in statements)
    assert (statements[0].params["whole"], statements[0].params["words"]) == ("chat", ["chat"])


async def test_a_word_of_a_longer_query_names_a_source_but_no_item(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a word of a longer query matches an item's name exactly: a channel named
    `general` would come before the source the question means. The index lines answer as
    the statement's exact match does, from its bound names: an item by the whole query, a
    source's card by the whole query or one of its words."""

    async def embedded(*_args: Any, **_kw: Any) -> list[float]:
        return [1.0, 0.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", embedded)
    world.stats.append(
        _row(SHARED, "item", NS, item_key="channel:g", item_name="general", content_state="current")
    )
    world.cards[("chat", SHARED.source_id)] = {"description": "Refund policy questions."}
    lines = _rows(
        {"card_type": "item", "card_key": "chat/channel:g", "name": "general", "similarity": 0.35}
        | {"item_key": "channel:g"},
        {"card_type": "source", "card_key": "chat", "name": "chat", "similarity": 0.55},
    )

    def named(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        whole, words = params["whole"], params["words"]
        return [
            r | {"exact": r["name"] == whole or (r["card_type"] == "source" and r["name"] in words)}
            for r in lines
        ]

    index.on("similarity", named)
    assert "card_type = 'source'" in catalog_section.catalog_store._EXACT
    hits, _ = await catalog_section.search(ORG, [NS], "what is the general refund policy", top_k=5)
    assert [h.name for h in hits] == ["chat", "general"]
    hits, _ = await catalog_section.search(ORG, [NS], "General", top_k=5)
    assert [h.name for h in hits] == ["general", "chat"]  # the whole query names the item
    hits, _ = await catalog_section.search(ORG, [NS], "the chat refunds", top_k=5)
    assert [h.name for h in hits] == ["chat", "general"]


async def test_a_failed_embed_keeps_the_namespaces_the_fanout_left_unread(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the partial leg of a query that could not be embedded drops the names
    the fan-out's limit left unread, which the section did not read either."""

    async def timeout(*_args: Any, **_kw: Any) -> Any:
        raise EmbedTimeoutError("the embedding provider did not answer")

    monkeypatch.setattr(catalog_section, "bounded_embed", timeout)
    index.on("lexical FROM", [])
    _lines_held(index, {NS: 1})
    _knowledge_fanout(monkeypatch, [], ["archive", "legal"])
    plan = replace(_plan(query="chat"), namespace_scope="all_mine")
    result = await catalog_section.CatalogSection().run(plan)
    assert (result.leg.state, result.leg.reason) == ("partial", "EMBED_TIMEOUT")
    assert result.leg.namespaces == ["archive", "legal"]
    _knowledge_fanout(monkeypatch, [])
    searched = await catalog_section.CatalogSection().run(plan)
    assert (searched.leg.state, searched.leg.namespaces) == ("partial", None)


def _knowledge_fanout(
    monkeypatch: pytest.MonkeyPatch, read: list[str], skipped: Sequence[str] = ()
) -> None:
    """The fan-out of `knowledge_search_fanout_kinds` under `all_mine` reads the addressed
    namespace and `read`, leaving `skipped`; any other reads the addressed one alone."""
    from server.auth import fanout
    from server.settings import settings

    async def fanned(
        org: str, namespace_scope: str | None, *, cap: Any = None, kinds: Any = None
    ) -> fanout.Fanout | None:
        if namespace_scope != "all_mine" or kinds != settings.knowledge_search_fanout_kinds:
            return None
        return fanout.Fanout(org=org, namespaces=(*read, *skipped), cap=len(read))

    monkeypatch.setattr(fanout, "fanout_to_search", fanned)


def _lines_held(index: RecordingCH, held: dict[str, int]) -> None:
    """The live lines each namespace of `held` holds, as the section's scope reads them;
    one not named holds none."""

    def counted(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"namespace": ns, "lines": held[ns]} for ns in params["ns"] if ns in held]

    index.on("count() AS lines", counted)


async def _embedded(*_args: Any, **_kw: Any) -> list[float]:
    return [1.0, 0.0]


async def test_the_section_reads_the_collections_the_knowledge_fanout_reaches(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the section reads the memory fan-out: a source kept in a collection,
    which the knowledge section reads from a memory namespace, would never be a hit. A
    namespace of the fan-out that holds no line is not read."""
    monkeypatch.setattr(catalog_section, "bounded_embed", _embedded)
    kept = "col-handbooks"
    world.sources[kept] = [replace(FOLDERS, namespace=kept)]
    world.readable.add(kept)
    line = {"card_type": "source", "card_key": "handbook", "name": "handbook"}
    index.on("similarity", _rows(line | {"namespace": kept, "similarity": 0.6, "exact": False}))
    held = {NS: 3, kept: 1}
    _lines_held(index, held)
    _knowledge_fanout(monkeypatch, [kept, "col-empty"])
    plan = replace(_plan(query="travel policy"), namespace_scope="all_mine")
    result = await catalog_section.CatalogSection().run(plan)
    [counted] = index.statements("count() AS lines")
    assert counted.params["ns"] == sorted([NS, kept, "col-empty"])
    assert index.statements("similarity")[-1].params["ns"] == sorted([NS, kept])
    assert [(h.namespace, h.name) for h in result.value["results"]] == [(kept, "handbook")]
    assert (result.leg.state, result.leg.namespaces) == ("searched", None)
    held.clear()  # no namespace holds a line: nothing to embed or read
    asked: list[str] = []

    async def embedding(_embedder: Any, query: str, **_kw: Any) -> list[float]:
        asked.append(query)
        return [1.0, 0.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", embedding)
    index.calls.clear()
    result = await catalog_section.CatalogSection().run(plan)
    assert asked == [] and index.statements("similarity") == []
    assert (result.value["results"], result.leg.state) == ([], "searched")


async def test_the_section_reads_the_scope_the_plan_resolved(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the section resolves the knowledge scope again although `build_plan`
    resolved it for the knowledge section: a second fan-out read per search, which could
    also disagree with the first. With no knowledge section in the plan, or a scope that
    failed to resolve, it resolves its own."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app.knowledge_search import SearchRequest
    from server.knowledge.app.repo_docs import RepoSearchRequest
    from server.knowledge.app.source_access import ReadPlan

    monkeypatch.setattr(catalog_section, "bounded_embed", _embedded)
    index.on("similarity", [])
    _lines_held(index, {NS: 2, "col-handbooks": 1})
    resolved: list[str] = []
    own = catalog_section.resolve_search

    async def resolve_search(input: Any, **kw: Any) -> Any:
        resolved.append(input.namespace)
        return await own(input, **kw)

    monkeypatch.setattr(catalog_section, "resolve_search", resolve_search)
    plan = _plan(query="travel policy")
    asked = KnowledgeSearchInput(org=ORG, namespace=NS, query=plan.query)
    base = SearchRequest(asked, (NS, "col-handbooks"), ("legal",))
    known = RepoSearchRequest(base, None, "", 0.0)
    result = await catalog_section.CatalogSection().run(
        replace(plan, knowledge=(known, ReadPlan(ORG)))
    )
    [counted] = index.statements("count() AS lines")
    assert (resolved, counted.params["ns"]) == ([], sorted([NS, "col-handbooks"]))
    assert (result.leg.state, result.leg.namespaces) == ("partial", ["legal"])
    for knowledge in (None, (RuntimeError("the scope did not resolve"), ReadPlan(ORG))):
        await catalog_section.CatalogSection().run(replace(plan, knowledge=knowledge))
    assert resolved == [NS, NS]


async def test_a_card_the_caller_has_read_is_no_hit(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `exclude` does not reach the section: a caller that already read a card
    through a hit's `next` would be served that card, and its items, again. The address
    goes to the memory section too, where it could be a key."""
    monkeypatch.setattr(catalog_section, "bounded_embed", _embedded)
    world.cards[("chat", SHARED.source_id)] = {"description": "Support chat."}
    index.on(
        "similarity",
        _rows(
            {"card_type": "source", "card_key": "chat", "name": "chat", "similarity": 0.7},
            {"card_type": "item", "card_key": "chat/channel:a", "name": "alpha"}
            | {"item_key": "channel:a", "similarity": 0.6},
            {"card_type": "source", "card_key": "private", "name": "private", "similarity": 0.5},
        ),
    )
    _lines_held(index, {NS: 3})
    read = card_uri(NS, "chat")
    exclude = seen_refs([read, "deploy-notes"])
    assert (exclude.cards, exclude.keys) == (frozenset({read}), (read, "deploy-notes"))
    plan = _plan(query="support chat")
    served = await catalog_section.CatalogSection().run(plan)
    assert [h.name for h in served.value["results"]] == ["chat", "alpha", "private"]
    result = await catalog_section.CatalogSection().run(replace(plan, exclude=exclude))
    assert [h.name for h in result.value["results"]] == ["private"]


async def test_the_sections_bound_is_one_of_lines_not_of_namespaces(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the section bounds its read by a count of namespaces: a source kept in
    the 40th namespace of the fan-out would never be a hit while the answer says it is
    complete. Past SCOPE_LINES_MAX lines, the namespaces that hold the rest are named in
    the leg, which stays searched (`namespace_bound`) unless the fan-out left namespaces
    unread, which it names too."""
    monkeypatch.setattr(catalog_section, "bounded_embed", _embedded)
    fanned = [NS, *(f"col-{n:02}" for n in range(39))]
    far = fanned[39]
    world.sources[far] = [replace(FOLDERS, namespace=far)]
    world.readable.add(far)
    line = {"card_type": "source", "card_key": "handbook", "name": "handbook"}
    index.on("similarity", _rows(line | {"namespace": far, "similarity": 0.6, "exact": False}))
    held = dict.fromkeys(fanned, 5)
    _lines_held(index, held)
    _knowledge_fanout(monkeypatch, fanned[1:])
    plan = replace(_plan(query="travel policy"), namespace_scope="all_mine")
    result = await catalog_section.CatalogSection().run(plan)
    assert index.statements("similarity")[-1].params["ns"] == sorted(fanned)
    assert [(h.namespace, h.name) for h in result.value["results"]] == [(far, "handbook")]
    assert (result.leg.state, result.leg.reason, result.leg.namespaces) == ("searched", None, None)
    full = catalog_section.INDEX_LINES_MAX
    held.update(dict.fromkeys(fanned, full))
    fit = catalog_section.SCOPE_LINES_MAX // full
    leg = (await catalog_section.CatalogSection().run(plan)).leg
    assert index.statements("similarity")[-1].params["ns"] == sorted(fanned[:fit])
    assert (leg.state, leg.reason, leg.namespaces) == ("searched", "namespace_bound", fanned[fit:])
    _knowledge_fanout(monkeypatch, fanned[1:], ["far"])
    leg = (await catalog_section.CatalogSection().run(plan)).leg
    assert (leg.state, leg.reason) == ("partial", "fanout_limit")
    assert leg.namespaces == [*fanned[fit:], "far"]


async def test_the_similarity_floor_is_the_live_setting(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the statement compares a line's similarity to any floor but
    `mcp_loom_search_catalog_min_similarity` as it stands at the call."""
    from server.settings import settings

    async def embedded(*_args: Any, **_kw: Any) -> list[float]:
        return [1.0, 0.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", embedded)
    monkeypatch.setattr(settings, "mcp_loom_search_catalog_min_similarity", 0.62)
    index.on("similarity", [])
    assert await catalog_section.search(ORG, [NS], "billing", top_k=5) == ([], None)
    [statement] = index.statements("knowledge_catalog_index")
    assert statement.params["floor"] == 0.62 and "{floor:Float64}" in statement.sql


def _labelled(monkeypatch: pytest.MonkeyPatch, label: str) -> list[set[str]]:
    """Every namespace reads `label`; the namespace sets each lookup was asked for."""
    asked: list[set[str]] = []

    async def labels(org: str, namespaces: Iterable[str]) -> dict[str, str]:
        asked.append(set(namespaces))
        return dict.fromkeys(asked[-1], label)

    monkeypatch.setattr(audience_label, "audience_labels", labels)
    return asked


async def test_a_hit_carries_its_cards_text_and_the_call_that_fetches_it(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def embedded(*_args: Any, **_kw: Any) -> list[float]:
        return [1.0, 0.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", embedded)
    asked = _labelled(monkeypatch, "group:eng")
    world.cards[("chat", SHARED.source_id)] = {
        "description": "Support chat. Every channel the team reads.",
        "item_descriptions": {"channel:b": "Billing questions."},
    }
    index.on(
        "similarity",
        _rows(
            {
                "card_type": "item",
                "card_key": "chat/channel:b",
                "name": "beta",
                "item_key": "channel:b",
                "similarity": 0.8,
                "exact": False,
            },
            {
                "card_type": "source",
                "card_key": "chat",
                "name": "chat",
                "similarity": 0.5,
                "exact": False,
            },
        ),
    )
    hits, failed = await catalog_section.search(ORG, [NS], "billing", top_k=5)
    assert failed is None
    item, source = (h.model_dump() for h in hits)
    fetch = {
        "op": "knowledge.get",
        "arguments": {"source_uri": card_uri(NS, "chat"), "namespace": NS},
    }
    assert item == {
        "type": "item",
        "name": "beta",
        "namespace": NS,
        "kind": "slack",
        "description": "Billing questions.",
        "mode": item["mode"],
        "state": item["state"],
        "source_uri": card_uri(NS, "chat"),
        "ref": card_ref(NS, "item", "chat/channel:b"),
        "matched_by": ["meaning"],
        "probe_state": None,
        "evidence": "discovery",
        "next": fetch,
        "audience_label": "group:eng",
    }
    assert asked == [{NS}], "one lookup for every hit"
    assert item["mode"] is not None
    assert (source["type"], source["description"]) == ("source", "Support chat.")
    assert source["next"] == fetch and source["source_uri"] == card_uri(NS, "chat")
    assert source["ref"] == card_ref(NS, "source", "chat") != item["ref"]
    [read] = index.statements("similarity")
    assert read.params["floor"] == pytest.approx(0.30) and read.params["q"] == [1.0, 0.0]


async def test_a_providers_hit_fetches_the_card_of_its_type(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a live source's hit fetches its card by name alone, which a document
    source of the same name answers in its place, is served from a card of another
    provider type that shares its name, or carries the address or ref of the source's
    card."""

    class _Sets:
        card_type = "repository_set"

        async def cards(self, org: str, namespaces: Any, *, names: Any = ()) -> list[CatalogCard]:
            return [
                CatalogCard(
                    type=self.card_type,
                    name="chat",
                    namespace=NS,
                    kind="repo_set",
                    engine="native",
                    owner="namespace",
                    state="unknown",
                )
            ]

        async def index_lines(self, org: str, namespace: str) -> list[catalog.IndexLine]:
            return []

    async def embedded(*_args: Any, **_kw: Any) -> list[float]:
        return [1.0, 0.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", embedded)
    catalog.register_provider(_Live())
    catalog.register_provider(_Sets())  # after the live provider: its card is read last
    index.on(
        "similarity",
        _rows(
            {"card_type": "registration", "card_key": "chat", "name": "chat", "similarity": 0.9},
            {"card_type": "source", "card_key": "chat", "name": "chat", "similarity": 0.8},
        ),
    )
    hits, _ = await catalog_section.search(ORG, [NS], "chat", top_k=5)
    assert [(h.type, h.kind, h.next and h.next.arguments["source_uri"]) for h in hits] == [
        ("registration", "live_clickhouse", card_uri(NS, "chat", "registration")),
        ("source", "slack", card_uri(NS, "chat")),
    ]
    assert [(h.source_uri, h.ref) for h in hits] == [
        (card_uri(NS, "chat", "registration"), card_ref(NS, "registration", "chat")),
        (card_uri(NS, "chat"), card_ref(NS, "source", "chat")),
    ]


async def test_a_provider_builds_only_the_cards_its_ranked_lines_name(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when serving a provider's hits asks it for every card of the namespaces, or
    asks it at all when only sources' lines rank."""
    asked: list[list[str]] = []

    class _Asked(_Live):
        async def cards(self, org: str, namespaces: Any, *, names: Any = ()) -> list[CatalogCard]:
            asked.append(sorted(names))
            return await super().cards(org, namespaces, names=names)

    async def embedded(*_args: Any, **_kw: Any) -> list[float]:
        return [1.0, 0.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", embedded)
    catalog.register_provider(_Asked())
    chat = {"card_type": "source", "card_key": "chat", "name": "chat", "similarity": 0.8}
    index.on("similarity", _rows(chat), times=1)
    hits, _ = await catalog_section.search(ORG, [NS], "chat", top_k=5)
    assert [h.type for h in hits] == ["source"] and asked == []
    events = {"card_type": "registration", "card_key": "events", "name": "events"}
    index.on("similarity", _rows(events | {"similarity": 0.9}, chat))
    hits, _ = await catalog_section.search(ORG, [NS], "chat events", top_k=5)
    assert [(h.type, h.name) for h in hits] == [("registration", "events"), ("source", "chat")]
    assert asked == [["events"]]


class _Ops(_Live):
    """`_Live`, whose `events` card lists the one operation `recent`: an operation of the
    source it does not list, such as `purge`, is one the reader's role or subject is not
    admitted to."""

    async def cards(self, org: str, namespaces: Any, *, names: Any = ()) -> list[CatalogCard]:
        call = NextCall(op="live.query", arguments={"calls": [{"op": f"{NS}/events/recent"}]})
        recent = LiveOperationView(
            id="recent",
            address=f"{NS}/events/recent",
            kind="query",
            title="Recent events.",
            example=call,
        )
        live = LiveCardView(
            source_name="events", engine="clickhouse", active_spec="d", operations=[recent]
        )
        found = await super().cards(org, namespaces, names=names)
        return [c.model_copy(update={"live": live}) if c.name == "events" else c for c in found]


EVENTS = {"card_type": "registration", "card_key": "events", "name": "events"}
RECENT = {
    "card_type": "operation",
    "card_key": "events/recent",
    "name": "recent",
    "item_key": "recent",
}
PURGE = {"card_type": "operation", "card_key": "events/purge", "name": "purge", "item_key": "purge"}


async def test_an_operations_hit_calls_it_and_no_exclude_of_a_card_leaves_it_out(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an operation the reader's card does not list is a hit, when an
    operation's hit reads a card rather than calling it or names another card than its
    live source's, when an `exclude` of its live source's typed address leaves the
    operation's hit out, or keeps the source's, or when an `exclude` of the operation's
    ref keeps it."""

    async def embedded(*_args: Any, **_kw: Any) -> list[float]:
        return [1.0, 0.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", embedded)
    _labelled(monkeypatch, "internal")
    catalog.register_provider(_Ops())
    index.on(
        "similarity",
        _rows(
            EVENTS | {"similarity": 0.9},
            RECENT | {"similarity": 0.8},
            PURGE | {"similarity": 0.7},  # not listed on the reader's card
        ),
    )
    hits, _ = await catalog_section.search(ORG, [NS], "recent events", top_k=5)
    assert [(h.type, h.name) for h in hits] == [
        ("registration", "events"),
        ("operation", f"{NS}/events/recent"),
    ]
    # The card lists the operation only to the roles and subjects it admits, not to every
    # reader of the namespace.
    assert [h.audience_label for h in hits] == ["internal", "item_access"]
    recent = hits[1]
    assert recent.next is not None and recent.next.op == "live.query"
    assert recent.source_uri == card_uri(NS, "events", "registration")
    assert recent.ref == card_ref(NS, "operation", "events/recent") != hits[0].ref
    seen = {card_uri(NS, "events", "registration")}
    hits, _ = await catalog_section.search(ORG, [NS], "recent events", top_k=5, seen=seen)
    assert [(h.type, h.name) for h in hits] == [("operation", f"{NS}/events/recent")]
    hits, _ = await catalog_section.search(ORG, [NS], "recent events", top_k=5, seen={recent.ref})
    assert [(h.type, h.name) for h in hits] == [("registration", "events")]


def _cut_to(sent: str) -> reach.Reach:
    """The reach of a search that names the audience `sent`, the caller alone for ""."""
    return reach.Reach(org=ORG, audience=reach.parse_audience(sent))


@pytest.mark.parametrize("sent", ["group:g", ""])
def test_a_hits_read_of_its_card_carries_the_audience_the_search_named(sent: str) -> None:
    """Fails when the read a catalogue hit names drops the audience its search was cut to,
    so following it reads the card for the caller alone, or names an audience the search
    did not."""
    card = CatalogCard(
        type="source",
        name="chat",
        namespace=NS,
        kind="slack",
        engine="native",
        owner="namespace",
        state="current",
    )
    with reach.bound(_cut_to(sent)):
        hit = catalog_section._hit(_card("chat", sim=0.5), card)
    assert hit is not None and hit.next is not None
    assert hit.next.op == "knowledge.get"
    assert hit.next.arguments == {"source_uri": card_uri(NS, "chat"), "namespace": NS} | (
        {"audience": sent} if sent else {}
    )


@pytest.mark.parametrize("sent", ["group:g", ""])
def test_an_operation_its_card_lists_is_a_hit_of_a_search_cut_to_an_audience(sent: str) -> None:
    """Fails when a search cut to an audience serves no hit of an operation the card read
    for that audience lists, whose `next` is the card's call naming the audience, or when
    it serves one of an operation the card does not list."""
    call = NextCall(
        op="live.query",
        arguments={"calls": [{"op": f"{NS}/events/recent"}]} | ({"audience": sent} if sent else {}),
    )
    recent = LiveOperationView(
        id="recent", address=f"{NS}/events/recent", kind="query", title="Recent.", example=call
    )
    card = CatalogCard(
        type="registration",
        name="events",
        namespace=NS,
        kind="live_clickhouse",
        engine="native",
        owner="namespace",
        state="unknown",
        live=LiveCardView(
            source_name="events", engine="clickhouse", active_spec="d", operations=[recent]
        ),
    )
    recent_line = RankedCard(**RECENT, namespace=NS, similarity=0.8)
    purge_line = RankedCard(**PURGE, namespace=NS, similarity=0.8)
    with reach.bound(_cut_to(sent)):
        hit = catalog_section._hit(recent_line, card)
        unlisted = catalog_section._hit(purge_line, card)
    assert hit is not None and (hit.type, hit.next) == ("operation", call)
    assert unlisted is None


@pytest.mark.parametrize(
    ("sent", "labels"),
    [
        ("group:g", ["group:g", "members", "group:g"]),
        ("", ["item_access", "item_access", "members"]),
    ],
)
async def test_an_operations_hit_reads_its_namespaces_label_under_an_audience_that_narrows(
    monkeypatch: pytest.MonkeyPatch, sent: str, labels: list[str]
) -> None:
    """Fails when an operation's hit of a search cut to an audience reads `item_access`,
    which a client posts to no audience, though the card read for that audience lists only
    an operation every reader of the namespace may call, and so reads other than its
    namespace's source card; when it reads the audience in a namespace the audience does
    not read; or when one read for the caller alone reads its namespace's label, though its
    card lists it to the caller's role and subject."""
    other = "finance"

    async def looked_up(org: str, namespaces: Iterable[str]) -> Any:
        return audience_label._Lookup(dict.fromkeys(namespaces, "members"))

    async def group_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({NS})

    monkeypatch.setattr(audience_label, "_labels", looked_up)
    monkeypatch.setattr(reach, "_namespaces", group_reads)

    def operation(namespace: str) -> CatalogSearchHit:
        return CatalogSearchHit(
            type="operation",
            name=f"{namespace}/events/recent",
            namespace=namespace,
            kind="query",
            state="current",
        )

    source = CatalogSearchHit(
        type="source", name="chat", namespace=NS, kind="slack", state="current"
    )
    hits = [operation(NS), operation(other), source]
    with reach.bound(_cut_to(sent)):
        await catalog_section._label(ORG, hits)
    assert [h.audience_label for h in hits] == labels


async def test_an_item_shown_by_name_alone_carries_no_text_and_a_hidden_one_nothing(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an item its reader sees by name alone carries its description or mode,
    or one the reader may not see is served or counted."""

    async def embedded(*_args: Any, **_kw: Any) -> list[float]:
        return [1.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", embedded)
    world.cards[("private", PRIVATE.source_id)] = {"item_descriptions": {"channel:p": "Plans."}}
    row = {
        "card_type": "item",
        "card_key": "private/channel:p",
        "name": "plans",
        "item_key": "channel:p",
        "similarity": 0.9,
        "exact": True,
    }
    index.on("similarity", _rows(row))
    world.admin = {NS}  # a namespace admin the access lists do not admit
    [hit] = (await catalog_section.search(ORG, [NS], "plans", top_k=5))[0]
    assert (hit.name, hit.description, hit.mode) == ("plans", None, None)
    world.admin = set()
    assert (await catalog_section.search(ORG, [NS], "plans", top_k=5))[0] == []
    world.admitted = frozenset({M_LIST})
    [hit] = (await catalog_section.search(ORG, [NS], "plans", top_k=5))[0]
    assert (hit.description, hit.mode is not None) == ("Plans.", True)


async def test_a_line_of_a_card_gone_since_is_not_served(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def embedded(*_args: Any, **_kw: Any) -> list[float]:
        return [1.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", embedded)
    index.on(
        "similarity",
        _rows(
            {
                "card_type": "source",
                "card_key": "retired",
                "name": "retired",
                "similarity": 0.9,
                "exact": True,
            },
            {
                "card_type": "item",
                "card_key": "chat/channel:gone",
                "name": "gone",
                "item_key": "channel:gone",
                "similarity": 0.8,
                "exact": False,
            },
            {"card_type": "later", "card_key": "x", "name": "x", "similarity": 0.8, "exact": False},
        ),
    )
    assert (await catalog_section.search(ORG, [NS], "retired", top_k=5))[0] == []


def _two_sources(index: RecordingCH, *, chat_exact: bool = False) -> None:
    """Two source cards the query means: `chat` ranked first, `private` second."""
    index.on(
        "similarity",
        _rows(
            {
                "card_type": "source",
                "card_key": "chat",
                "name": "chat",
                "similarity": 0.9,
                "exact": chat_exact,
            },
            {
                "card_type": "source",
                "card_key": "private",
                "name": "private",
                "similarity": 0.85,
                "exact": False,
            },
        ),
    )


class _Reads:
    """`read_receipts.card_reads` stood in: the cards each call asks for, with the query
    tag it ran under, answered with `reads` or by raising `fails`."""

    def __init__(self, reads: dict[Any, int], fails: Exception | None = None) -> None:
        self.reads, self.fails = reads, fails
        self.asked: list[list[Any]] = []
        self.tags: list[str] = []

    async def __call__(self, org: str, cards: Any, *, days: int) -> dict[Any, int]:
        from server.core.ch import current_query_tag

        assert (org, days) == (ORG, 30)
        self.asked.append(list(cards))
        self.tags.append(current_query_tag())
        if self.fails is not None:
            raise self.fails
        return self.reads


@pytest.fixture
def embedded(monkeypatch: pytest.MonkeyPatch) -> None:
    async def vector(*_args: Any, **_kw: Any) -> list[float]:
        return [1.0]

    monkeypatch.setattr(catalog_section, "bounded_embed", vector)


def _usage(monkeypatch: pytest.MonkeyPatch, reads: _Reads, weight: float) -> None:
    """The prior at `weight`, with receipts on and the reads `reads` answers."""
    from server.memory.app import read_receipts
    from server.settings import settings

    monkeypatch.setattr(settings, "search_catalog_usage_prior_weight", weight)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    monkeypatch.setattr(read_receipts, "card_reads", reads)


@pytest.mark.usefixtures("world", "embedded")
async def test_with_no_weight_the_cards_reads_are_not_asked(
    index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = _Reads({(NS, "source:private"): 9})
    _usage(monkeypatch, reads, 0.0)
    _two_sources(index)
    hits, _ = await catalog_section.search(ORG, [NS], "chat", top_k=5)
    assert [h.name for h in hits] == ["chat", "private"] and reads.asked == []


@pytest.mark.usefixtures("world", "embedded")
async def test_the_callers_reads_lift_a_shown_card_from_past_top_k(
    index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the reads of a card shown past `top_k` do not lift it into the answer,
    when the cards asked for are not those shown, or when the read runs under no tag of
    its own."""
    reads = _Reads({(NS, "source:private"): 3})
    _usage(monkeypatch, reads, 0.06)
    _two_sources(index)
    with query_tag_of("search.query"):
        hits, failed = await catalog_section.search(ORG, [NS], "chat", top_k=1)
    assert ([h.name for h in hits], failed) == (["private"], None)
    assert reads.asked == [[(NS, "source:chat"), (NS, "source:private")]]
    assert reads.tags == ["search.query search.catalog.usage"]


@pytest.mark.usefixtures("world", "embedded")
async def test_the_reads_of_a_live_sources_card_lift_its_registration_and_operation_hits(
    index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a live source's hit, or one of its operations' hits, asks for its reads
    under another key than its live source's typed card (`registration:<name>`), the key
    a `knowledge.get` of that card leaves, or when those reads do not lift both hits."""
    catalog.register_provider(_Ops())
    rows = (
        {"card_type": "source", "card_key": "chat", "name": "chat", "similarity": 0.9},
        EVENTS | {"similarity": 0.85},
        RECENT | {"similarity": 0.8},
    )
    index.on("similarity", _rows(*({**row, "exact": False} for row in rows)))
    reads = _Reads({(NS, "registration:events"): 3})
    _usage(monkeypatch, reads, 0.06)
    hits, _ = await catalog_section.search(ORG, [NS], "recent events", top_k=5)
    assert reads.asked == [
        [(NS, "source:chat"), (NS, "registration:events"), (NS, "registration:events")]
    ]
    assert [(h.type, h.name) for h in hits] == [
        ("registration", "events"),
        ("operation", f"{NS}/events/recent"),
        ("source", "chat"),
    ]


@pytest.mark.usefixtures("embedded")
async def test_a_card_the_query_names_leaves_the_prior_its_first_twenty_cards(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a card the query names exactly takes a place among the cards the prior
    can move, so the twentieth card after it is not asked for and can never rise."""
    others = [f"s{i:02}" for i in range(catalog_usage.PRIOR_TOP)]
    world.sources[NS] = [*world.sources[NS], *map(_source, others)]
    meant = (
        {"card_type": "source", "card_key": n, "name": n, "similarity": 0.9 - i / 1000}
        for i, n in enumerate(others)
    )
    named = {"card_type": "source", "card_key": "chat", "name": "chat", "similarity": 0.99}
    index.on("similarity", _rows(named, *({**row, "exact": False} for row in meant)))
    reads = _Reads({(NS, f"source:{others[-1]}"): 4})
    _usage(monkeypatch, reads, 0.06)
    hits, _ = await catalog_section.search(ORG, [NS], "chat", top_k=5)
    assert reads.asked == [[(NS, f"source:{n}") for n in others]]
    assert [h.name for h in hits] == ["chat", *others[:4]]


@pytest.mark.usefixtures("embedded")
async def test_a_card_or_item_the_reader_is_not_shown_is_neither_asked_for_nor_served(
    world: _World, index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the usage read names a card of a namespace the caller reads that it is
    not shown, one its source list no longer holds or an item its access list hides, or
    when a hit names one, however often the caller read it."""
    world.cards[("private", PRIVATE.source_id)] = {"item_descriptions": {"channel:p": "Plans."}}
    reads = _Reads({(NS, "source:retired"): 9, (NS, "source:private"): 9})
    _usage(monkeypatch, reads, 0.06)
    hidden_item = {"card_type": "item", "card_key": "private/channel:p", "item_key": "channel:p"}
    rows = (
        {"card_type": "source", "card_key": "retired", "name": "retired", "similarity": 0.95},
        {**hidden_item, "name": "plans", "similarity": 0.9},
        {"card_type": "source", "card_key": "chat", "name": "chat", "similarity": 0.8},
    )
    index.on("similarity", _rows(*({**row, "exact": False} for row in rows)))
    hits, _ = await catalog_section.search(ORG, [NS], "plans", top_k=5)
    assert [h.name for h in hits] == ["chat"]
    assert reads.asked == [[(NS, "source:chat")]]


@pytest.mark.parametrize("unreadable", ["receipts_off", "delegated"])
@pytest.mark.usefixtures("world", "embedded")
async def test_a_request_whose_own_reads_cannot_be_read_asks_none_and_shows_top_k(
    index: RecordingCH, monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    """Fails when a request whose own card reads cannot be read asks for them, or is
    shown more cards than `top_k` for a prior that cannot move them."""
    from server.auth import context as auth_context
    from server.settings import settings
    from tests.unit.test_catalog_cards import AUTH

    reads = _Reads({(NS, "source:private"): 3})
    _usage(monkeypatch, reads, 0.06)
    if unreadable == "receipts_off":
        monkeypatch.setattr(settings, "read_receipts_enabled", False)
    else:
        monkeypatch.setattr(auth_context, "current_auth", lambda: replace(AUTH, creator="root"))
    limits: list[int] = []
    served = catalog_section._served

    async def counted(org: str, ranked: Any, limit: int) -> Any:
        limits.append(limit)
        return await served(org, ranked, limit)

    monkeypatch.setattr(catalog_section, "_served", counted)
    _two_sources(index)
    hits, _ = await catalog_section.search(ORG, [NS], "chat", top_k=1)
    assert ([h.name for h in hits], reads.asked, limits) == (["chat"], [], [1])


@pytest.mark.usefixtures("world", "embedded")
async def test_a_card_the_query_names_stays_first_whatever_the_reads(
    index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = _Reads({(NS, "source:private"): 50})
    _usage(monkeypatch, reads, 0.06)
    _two_sources(index, chat_exact=True)
    hits, _ = await catalog_section.search(ORG, [NS], "chat", top_k=5)
    assert [h.name for h in hits] == ["chat", "private"]
    assert reads.asked == [[(NS, "source:private")]]  # the named card is not moved


@pytest.mark.usefixtures("world", "embedded")
async def test_an_unread_usage_serves_the_order_without_it_and_says_so(
    index: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.observability import degradations

    _usage(monkeypatch, _Reads({}, fails=ConnectionError("down")), 0.06)
    _two_sources(index)
    with degradations.scoped() as notes:
        hits, failed = await catalog_section.search(ORG, [NS], "chat", top_k=1)
    assert ([h.name for h in hits], failed) == (["chat"], None)
    assert any("search.query: catalog_usage_unread" in str(n) for n in notes)


@pytest.mark.usefixtures("world", "embedded")
async def test_an_excluded_card_ref_is_left_out(index: RecordingCH) -> None:
    _two_sources(index)
    hits, _ = await catalog_section.search(
        ORG, [NS], "chat", top_k=5, seen=frozenset({card_ref(NS, "source", "chat")})
    )
    assert [h.name for h in hits] == ["private"]


@pytest.mark.usefixtures("world", "embedded")
async def test_a_shown_card_is_noted_and_its_parked_ref_serves_it_again(
    index: RecordingCH,
) -> None:
    """Fails when a shown hit is not noted as its card in a bound ref book, or when its
    parked ref does not serve the hit as the reader is shown it now, as it matched: a
    card gone, of a namespace the caller no longer reads or malformed counts as failed."""
    from server.memory.app.loom_search import parked

    index.on(
        "similarity",
        _rows(
            {
                "card_type": "item",
                "card_key": "chat/channel:b",
                "name": "beta",
                "item_key": "channel:b",
                "similarity": 0.8,
                "exact": False,
                "lexical": 1,
            },
        ),
    )
    with parked.ref_book() as book:
        [hit], _ = await catalog_section.search(ORG, [NS], "beta", top_k=5)
    ref = book.notes[("catalog", hit.ref)]
    assert ref == parked.catalog_ref(NS, "item", "chat/channel:b", "channel:b")
    stored = {**ref, "matched_by": hit.matched_by}
    gone = parked.catalog_ref(NS, "item", "chat/channel:zz", "channel:zz")
    served, failed = await catalog_section.serve_parked(
        ORG,
        {NS},
        [
            (0, stored),
            (1, gone),
            (2, {**stored, "ns": "finance"}),
            (3, {**stored, "card": ["later", "x", ""]}),
            (4, {**stored, "card": "chat"}),
        ],
    )
    assert served == [(0, hit.model_dump())] and failed == 4
    assert hit.matched_by == ["words", "meaning"]
    served, failed = await catalog_section.serve_parked(ORG, {"finance"}, [(0, stored)])
    assert (served, failed) == ([], 1)


@pytest.mark.usefixtures("world", "embedded")
async def test_a_parked_operation_hit_is_served_again_and_one_outside_the_audience_fails(
    index: RecordingCH,
) -> None:
    """Fails when an operation's hit is not noted as its line in a bound ref book, when
    its parked ref does not serve the same hit from its live source's card, or when the
    parked ref of an operation that card does not list, one outside the reader's audience,
    is served rather than counted as failed."""
    from server.memory.app.loom_search import parked

    catalog.register_provider(_Ops())
    index.on("similarity", _rows(RECENT | {"similarity": 0.8, "exact": False}))
    with parked.ref_book() as book:
        [hit], _ = await catalog_section.search(ORG, [NS], "recent events", top_k=5)
    ref = book.notes[("catalog", hit.ref)]
    assert ref == parked.catalog_ref(NS, "operation", "events/recent", "recent")
    stored = {**ref, "matched_by": hit.matched_by}
    purge = parked.catalog_ref(NS, "operation", "events/purge", "purge")
    served, failed = await catalog_section.serve_parked(ORG, {NS}, [(0, stored), (1, purge)])
    assert served == [(0, hit.model_dump())] and failed == 1
    assert hit.type == "operation" and hit.next is not None and hit.next.op == "live.query"
