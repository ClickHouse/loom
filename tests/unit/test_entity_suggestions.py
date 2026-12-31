"""`entity.suggestions` and the worklist's `entity_suggestion` kind, over the pairs table on
clickhouse-local: a page lists the open suggestions no decision in force holds, oldest
first, each with its evidence and what each end is (a record's first names, origin,
partition and state; a name-only mention's text and the first item mentioning it the
caller may read, none when it may read none); the counts and the worklist's count leave
out the same pairs the list leaves out; a page continues after its last pair and a cursor
sent with other filters or by another caller is refused; the decided and dropped states
list their own rows, a decided one with its decision, and a pair a decision in force holds
lists as decided whatever its suggestion row says; a page's ends take one record read per
entity kind and one mention read, however many pairs it lists; the worklist counts
each kind's open suggestions, oldest first; and the mention read binds the readable
namespaces and reads in the link table's key order, stopping at its limit; the example
read stops each key at its own bound, however many items mention the key before it; a
later page of either starts at the granule holding its position; and a name-only end's
example is named as the links read names it, a mirrored copy by its registration and its
address; and an audience narrows the example to an item it reads too, and is echoed.

The reads of `entity.decide` and `entity.history` on addresses run here on the real
statements: a decision finds its pair by its key however many pairs name its record, a
decision row and its revoked version read back field for field, the joined read takes
the decisions on two records alone, and an address's history pages its decisions in the
read. A mirrored copy the caller's check refuses takes no place in the dry run's read of
mention links nor among a name-only end's example items: each answer is the one given
where the copy does not exist. Skips without the clickhouse binary."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pydantic
import pytest

from server.auth import reach as auth_reach
from server.core import cursor_envelope, label_scope, request_work
from server.core.errors import CursorFiltersChangedError, ValidationError
from server.core.label_scope import LabelScope
from server.knowledge.app import copy_freshness, entity_link_reads, item_links_read
from server.knowledge.domain.addresses import (
    ENTITY_ADDRESS_CHARS_MAX,
    ENTITY_KEY_CHARS_MAX,
    entity_address,
    key,
)
from server.knowledge.store import item_links as link_store
from server.memory.api.models_entity import (
    EntityDecideInput,
    EntityHistoryInput,
    EntitySuggestionsInput,
)
from server.memory.app import (
    entity_address_decide,
    entity_decide,
    entity_history,
    entity_suggestions,
)
from server.memory.domain.entity_kinds import pair_ends
from server.memory.domain.entity_suggest import PairEvidence, PairRow
from server.memory.domain.worklist import ENTITY_SUGGESTION, Caller
from server.memory.store import entity_pairs
from server.observability import degradations
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit import item_link_rows
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.principals import acting_as, principal
from tests.unit.test_entity_decide_addresses import (
    BILLING,
    NS,
    ORG,
    PAY,
    SOURCE_ID,
    A,
    B,
    C,
    Desk,
    _commit,
    _input,
    _slow_pages,
)
from tests.unit.test_entity_read import T0, World, _record

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

STORED = {
    f: getattr(entity_pairs, f)
    for f in (
        "pair_rows",
        "in_force_on",
        "history_rows",
        "suggestions_naming",
        "open_suggestion_forms",
        "by_decision_id",
        "record_decisions_naming",
        "insert",
    )
}
OLD = "entity:service/old"
# The links read's own visibility check, which the desk replaces with a list of hidden items.
VISIBLE = item_links_read.visible
# The mention reads, which the desk replaces with reads of its list of mentions.
MENTION_READS: dict[Any, dict[str, Any]] = {
    module: {f: getattr(module, f) for f in ("mention_ends", "mention_examples")}
    for module in (entity_link_reads, link_store)
}


class Shelf:
    """The world and desk of the decision tests, with the pairs table on clickhouse-local."""

    def __init__(self, desk: Desk, kept: KeptCH) -> None:
        self.desk, self.world, self.kept = desk, desk.world, kept
        self.minute = 0

    async def suggest(
        self,
        a: str,
        b: str,
        *,
        state: str = "open",
        reason: str = "",
        kind: str = "service",
        pair_kind: str = "mention_record",
    ) -> None:
        """A suggestion row on (a, b), each opened a minute after the one before."""
        left, right = pair_ends(a, b)
        self.minute += 1
        evidence = PairEvidence(kind, left, right, pair_kind, 0.8, ("handle",))  # type: ignore[arg-type]
        row = entity_pairs.pair_row(
            ORG,
            NS,
            evidence,
            co_mentions=2,
            opened_at=T0 + timedelta(minutes=self.minute),
            version=1,
            actor="process:entity-resolution",
            source_class="derived",
            state=state,
            reason=reason,
        )
        await self.kept.insert(entity_pairs.TABLE, [row])

    async def decide(self, a: str, b: str, made: str, *, at: datetime = T0) -> None:
        """A `same` in force on (a, b) whose suggestion row was not settled."""
        left, right = pair_ends(a, b)
        row = entity_pairs.decision_row(
            ORG,
            NS,
            kind="service",
            left=left,
            right=right,
            decision_id=made,
            pair_kind="mention_record",
            decision="same",
            keep=BILLING,
            reason="one service",
            actor="human:ana@example.com",
            source_class="asserted",
            person_keys=[],
            decided_at=at,
            version=2,
        )
        await self.kept.insert(entity_pairs.TABLE, [row])

    async def page(self, **kw: Any) -> Any:
        return await entity_suggestions.handle_entity_suggestions(
            EntitySuggestionsInput(org=ORG, namespace=NS, **kw)
        )


@pytest.fixture
def shelf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Shelf]:
    with acting_as(
        principal("admin", namespaces=("eng",), subject="ana@example.com", service_account=False)
    ):
        world = World(monkeypatch)
        world.records += [_record(NS, "billing"), _record(NS, "aa"), _record(NS, "bb")]
        desk = Desk(world, monkeypatch)
        for name, stored in STORED.items():
            monkeypatch.setattr(entity_pairs, name, stored)
        kept = KeptCH(tmp_path, ddl("entity_pairs"))
        monkeypatch.setattr(entity_pairs, "_default_client", lambda: kept)
        yield Shelf(desk, kept)


async def test_a_page_lists_open_pairs_with_their_evidence_and_what_each_end_is(
    shelf: Shelf,
) -> None:
    await shelf.suggest(PAY, BILLING)
    await shelf.suggest(A, B, pair_kind="record_record")
    await shelf.suggest(OLD, BILLING)
    await shelf.decide(OLD, BILLING, "00000000-0000-4000-8000-000000000001")
    await shelf.suggest(C, BILLING, state="dropped", reason="over_cap")
    shelf.desk.mention(PAY, "kb://docs/secret.md", "kb://docs/a.md")
    shelf.desk.hidden.add("kb://docs/secret.md")
    got = await shelf.page()
    assert [(p.left, p.right) for p in got.pairs] == [(BILLING, PAY), (A, B)]
    assert (got.open_total, got.dropped_total, got.next_cursor, got.truncated) == (
        2,
        1,
        None,
        False,
    )
    first = got.pairs[0]
    assert (first.pair_kind, first.state, first.decision) == ("mention_record", "open", None)
    assert first.evidence.model_dump() == {
        "shared_keys": ["handle"],
        "name_score": 0.8,
        "co_mentions": 2,
    }
    record, mention = first.left_view, first.right_view
    assert (record.end, record.names, record.origin, record.partition, record.state) == (
        "record",
        ["Billing"],
        "catalog:repos/list",
        "",
        "live",
    )
    assert (mention.end, mention.text, mention.example_item, mention.example_namespace) == (
        "mention",
        "pay",
        "kb://docs/a.md",
        "docs",
    )
    assert {got.pairs[1].left_view.end, got.pairs[1].right_view.end} == {"record"}
    shelf.desk.hidden.add("kb://docs/a.md")
    unseen = (await shelf.page(limit=1)).pairs[0].right_view
    assert (unseen.example_item, unseen.example_namespace) == (None, None)
    other = await shelf.page(kind="person")
    assert (other.pairs, other.open_total, other.dropped_total) == ([], 0, 0)
    dropped = await shelf.page(state="dropped")
    assert [(p.right, p.state, p.dropped_reason) for p in dropped.pairs] == [
        (C, "dropped", "over_cap")
    ]


async def test_a_mention_end_names_a_mirrored_copy_as_the_links_read_names_it(
    shelf: Shelf,
) -> None:
    await shelf.suggest(PAY, BILLING)
    desk = shelf.desk
    desk.scope.mirrors = ("mirror",)
    desk.scope.plan.sources = {("mirror", SOURCE_ID): "docs"}
    copy = f"kb://docs/a.md#{SOURCE_ID}"
    desk.tags[copy] = [f"source-id:{SOURCE_ID}"]
    desk.mention(PAY, copy, ns="mirror")
    [pair] = (await shelf.page()).pairs
    assert (pair.right_view.example_item, pair.right_view.example_namespace) == (
        "kb://docs/a.md",
        "docs",
    )


async def test_an_audience_narrows_the_example_item_and_is_echoed(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a name-only end's example is an item of a namespace the admin reads and
    the call's audience does not, or when the answer does not echo the audience: the
    example is the first item both of them may read, none when there is no such item."""
    await shelf.suggest(PAY, BILLING)
    desk = shelf.desk
    desk.mention(PAY, "kb://docs/a.md")
    desk.mention(PAY, "kb://hr/b.md", ns="hr")
    monkeypatch.setattr(desk.scope, "labels", LabelScope(targets=None), raising=False)
    monkeypatch.setattr(desk.scope, "label_targets", lambda: ["docs", NS, "hr"])
    monkeypatch.setattr(item_links_read, "visible", VISIBLE)
    reads = {NS, "hr"}

    async def audience_namespaces(org: str, audience: auth_reach.Audience) -> frozenset[str]:
        return frozenset(reads)

    async def served(org: str, ns: str, uris: Any, **_: Any) -> list[str]:
        return list(uris)

    monkeypatch.setattr(auth_reach, "_namespaces", audience_namespaces)
    monkeypatch.setattr(copy_freshness, "served", served)
    op = OPERATIONS_BY_NAME["entity.suggestions"]
    admin = principal(
        "admin", namespaces=(NS, "docs", "hr"), subject="ana@example.com", service_account=False
    )

    async def for_group() -> Any:
        # One request: the audience's namespaces are read once per bound request.
        group = auth_reach.Reach(org=ORG, audience=auth_reach.parse_audience("group:g"))
        with auth_reach.bound(group):
            return gates.echoed(op, await shelf.page(audience="group:g"))

    with acting_as(admin):
        alone = gates.echoed(op, await shelf.page())
        kept = await for_group()
        reads.discard("hr")
        none = await for_group()
    shown = [
        (got.pairs[0].right_view.example_namespace, got.pairs[0].right_view.example_item)
        for got in (alone, kept, none)
    ]
    assert shown == [("docs", "kb://docs/a.md"), ("hr", "kb://hr/b.md"), (None, None)]
    assert (alone.audience, kept.audience, none.audience) == (None, "group:g", "group:g")
    assert "audience" not in alone.model_dump()


async def test_a_decided_pair_lists_with_the_decision_in_force_on_it(shelf: Shelf) -> None:
    await shelf.suggest(OLD, BILLING, state="decided")
    await shelf.decide(OLD, BILLING, "00000000-0000-4000-8000-000000000001")
    got = await shelf.page(state="decided")
    [pair] = got.pairs
    assert pair.decision is not None
    assert (pair.decision.decision_id, pair.decision.actor, pair.decision.keep) == (
        "00000000-0000-4000-8000-000000000001",
        "human:ana@example.com",
        BILLING,
    )
    assert (await shelf.page()).pairs == []


async def test_a_pair_a_decision_holds_lists_as_decided_whatever_its_row_says(
    shelf: Shelf,
) -> None:
    made = "00000000-0000-4000-8000-000000000001"
    # A commit that failed after its decision row left the suggestion row open; a revoke
    # that failed after its revoked version left this one decided with no decision.
    await shelf.suggest(OLD, BILLING)
    await shelf.decide(OLD, BILLING, made)
    await shelf.suggest(PAY, BILLING, state="decided")
    got = await shelf.page(state="decided")
    assert [(p.right, p.state, p.decision and p.decision.decision_id) for p in got.pairs] == [
        (OLD, "decided", made),
        (PAY, "decided", None),
    ]
    first = await shelf.page(state="decided", limit=1)
    rest = await shelf.page(state="decided", limit=1, cursor=first.next_cursor)
    assert [p.right for p in (*first.pairs, *rest.pairs)] == [OLD, PAY]
    assert rest.next_cursor is None
    assert (await shelf.page(state="decided", kind="person")).pairs == []
    opened = await shelf.page()
    assert (opened.pairs, opened.open_total) == ([], 0)


async def test_a_page_continues_after_its_last_pair_for_its_own_filters_and_caller(
    shelf: Shelf,
) -> None:
    mentions = [f"entity:service/m{i}" for i in range(3)]
    for m in mentions:
        await shelf.suggest(m, BILLING)
    first = await shelf.page(limit=2)
    assert [p.right for p in first.pairs] == mentions[:2]
    assert first.truncated and first.next_cursor
    rest = await shelf.page(limit=2, cursor=first.next_cursor)
    assert ([p.right for p in rest.pairs], rest.next_cursor) == (mentions[2:], None)
    with pytest.raises(CursorFiltersChangedError):
        await shelf.page(limit=2, state="dropped", cursor=first.next_cursor)
    with acting_as(principal("admin", namespaces=("eng",), subject="bo@example.com")):
        with pytest.raises(ValidationError):
            await shelf.page(limit=2, cursor=first.next_cursor)


async def test_a_page_reads_its_ends_in_a_fixed_number_of_reads(shelf: Shelf) -> None:
    for i in range(6):
        await shelf.suggest(f"entity:service/m{i}", BILLING)
        await shelf.suggest(f"entity:person/p{i}", "entity:person/ada", kind="person")
    shelf.world.records.append(_record(NS, "ada", kind="person"))
    shelf.world.key_reads.clear()
    got = await shelf.page(limit=12)
    assert len(got.pairs) == 12
    assert sorted(kind for _, kind, _ in shelf.world.key_reads) == ["person", "service"]
    assert shelf.desk.example_reads == 1


def test_a_pair_of_the_longest_addresses_fits_a_cursor_and_a_decision() -> None:
    kind = "k" * 64
    left, right = (entity_address(kind, c * ENTITY_KEY_CHARS_MAX) for c in "ab")
    assert len(left) == ENTITY_ADDRESS_CHARS_MAX
    EntityDecideInput(org=ORG, namespace=NS, decision="same", entity=left, other=right)
    row = PairRow(
        NS,
        kind,
        left,
        right,
        "",
        "mention_record",
        "open",
        0.0,
        (),
        0,
        (),
        "",
        "",
        T0,
        None,
        None,
        1,
    )
    with acting_as(principal("admin", subject="ana@example.com")):
        digest = cursor_envelope.filters_digest(
            {"org": ORG, "namespace": NS, "kind": None, "state": "open"}
        )
        cursor = entity_suggestions._cursor(ORG, row, digest)
        EntitySuggestionsInput(org=ORG, namespace=NS, cursor=cursor)
        assert entity_suggestions._after(cursor, ORG, digest) == (T0, kind, left, right)


def test_a_page_takes_at_most_two_hundred_pairs() -> None:
    with pytest.raises(pydantic.ValidationError):
        EntitySuggestionsInput(org=ORG, namespace=NS, limit=201)


async def test_the_worklist_counts_each_kinds_open_suggestions_oldest_first(
    shelf: Shelf,
) -> None:
    await shelf.suggest("entity:person/p1", "entity:person/ada", kind="person")
    for m in ("m1", "m2", "m3"):
        await shelf.suggest(f"entity:service/{m}", BILLING)
    await shelf.suggest(OLD, BILLING)
    await shelf.decide(OLD, BILLING, "00000000-0000-4000-8000-000000000001")
    await shelf.suggest(C, BILLING, state="dropped")
    caller = Caller(role="admin", subject="ana@example.com")
    total, capped, entries = await entity_suggestions.entity_suggestions_waiting(
        ORG, NS, 10, caller
    )
    assert (total, capped) == (2, False)
    assert [(e.kind, e.target_key, e.open_count, e.state) for e in entries] == [
        (ENTITY_SUGGESTION, "person", 1, "open"),
        (ENTITY_SUGGESTION, "service", 3, "open"),
    ]
    counted = await entity_suggestions.entity_suggestions_waiting(ORG, NS, 0, caller)
    assert (counted[0], counted[2], counted.open_total) == (2, [], 4)


async def test_the_mention_read_binds_the_readable_namespaces_and_a_bound_per_key(
    tmp_path: Path,
) -> None:
    kept = item_link_rows.kept(tmp_path)
    rows = [
        item_link_rows.link(f"kb://docs/{i}.md", PAY, ns="docs", version=i + 1) for i in range(4)
    ]
    rows += [
        item_link_rows.link("kb://hr/x.md", PAY, ns="hr"),
        item_link_rows.link("kb://docs/gone.md", PAY, ns="docs", removed=True),
        item_link_rows.link("kb://docs/b.md", BILLING, ns="docs"),
    ]
    await item_link_rows.insert(kept, "loom.item_links", rows)
    keys = [key(ORG, PAY), key(ORG, BILLING)]
    ends = await link_store.mention_ends(ORG, keys, ["docs"], limit=10, ch=kept)  # type: ignore[arg-type]
    assert sorted((r.namespace, r.owner_uri) for r in ends) == [
        ("docs", "kb://docs/0.md"),
        ("docs", "kb://docs/1.md"),
        ("docs", "kb://docs/2.md"),
        ("docs", "kb://docs/3.md"),
        ("docs", "kb://docs/b.md"),
    ]
    some = await link_store.mention_examples(ORG, keys, ["docs", "hr"], per_key=2, ch=kept)  # type: ignore[arg-type]
    by_key = {k: [r.owner_uri for r in some if r.end_key == k] for k in keys}
    assert (len(by_key[key(ORG, PAY)]), by_key[key(ORG, BILLING)]) == (2, ["kb://docs/b.md"])
    assert await link_store.mention_ends(ORG, keys, [], limit=10, ch=kept) == []  # type: ignore[arg-type]


async def test_the_mention_read_reads_in_key_order_and_stops_at_its_limit(tmp_path: Path) -> None:
    kept = KeptCH(tmp_path, ddl("item_link_ends"))
    await kept.execute(
        "INSERT INTO loom.item_link_ends (org, end_key, relation, direction, namespace, "
        "owner_uri, asserter, other_key, end_address, other_address, basis, authority, "
        "valid_from, valid_to, asserted_revision, asserted_at, removed, removed_at, actor, "
        "source_class, version) "
        "SELECT {org:String}, {k:UInt64}, 'mentions', 'in', 'docs', "
        "concat('kb://docs/', leftPad(toString(number), 5, '0'), '.md'), 'stated', number, "
        "{pay:String}, 'kb://docs/x.md', 'stated', 'lead', now64(3), now64(3), 1, now64(3), 0, "
        "now64(3), 'human:ana', 'derived', 1 FROM numbers(5000)",
        {"org": ORG, "k": key(ORG, PAY), "pay": PAY},
    )
    params: dict[str, Any] = {"org": ORG, "keys": [key(ORG, PAY)], "limit": 1001}
    # under a label condition that reads a shadow's sets beside the namespace
    labels = LabelScope(targets=("docs",), shadows={"docs~derived": (7,)})
    sql = label_scope.fill(link_store.MENTION_ENDS, labels, params)
    plan = await kept.query_all(f"EXPLAIN actions = 1 {sql}", params)
    assert "Read type: InOrder" in "\n".join(str(*r.values()) for r in plan)
    # It stops after the granule holding its 1,001st row: at most two of 1,024 rows.
    assert kept.rows_read(sql, params) <= 2 * 1024


# `{n}` items of `docs` mentioning the key `{k}`, the item numbered `i` at place `i`.
_MENTIONS_INSERT = (
    "INSERT INTO loom.item_link_ends (org, end_key, relation, direction, namespace, "
    "owner_uri, asserter, other_key, end_address, other_address, basis, authority, "
    "valid_from, valid_to, asserted_revision, asserted_at, removed, removed_at, actor, "
    "source_class, version) "
    "SELECT {org:String}, {k:UInt64}, 'mentions', 'in', 'docs', "
    "concat('kb://docs/', leftPad(toString(number), 5, '0'), '.md'), 'stated', number, "
    "{a:String}, 'kb://docs/x.md', 'stated', 'lead', now64(3), now64(3), 1, now64(3), 0, "
    "now64(3), 'human:ana', 'derived', 1 FROM numbers({n:UInt32})"
)


async def test_the_example_read_stops_each_key_at_its_own_bound(tmp_path: Path) -> None:
    kept = KeptCH(tmp_path, ddl("item_link_ends"))
    keys = sorted([key(ORG, PAY), key(ORG, BILLING)])
    # The first key in key order is mentioned by 5,000 items, the second by three.
    for k, n in zip(keys, (5000, 3), strict=True):
        await kept.execute(_MENTIONS_INSERT, {"org": ORG, "k": k, "a": PAY, "n": n})
    sent: list[tuple[str, dict[str, Any]]] = []

    class Sent:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return await kept.query_all(sql, params)

    got = await link_store.mention_examples(ORG, keys, ["docs"], per_key=3, ch=Sent())  # type: ignore[arg-type]
    assert sorted(r.end_key for r in got) == sorted(keys * 3)
    [(sql, params)] = sent
    # The chDB driver appends a SETTINGS clause of its own to each statement.
    appended = await kept.query_all(f"{sql}\n SETTINGS max_execution_time = '30'", params)
    assert len(appended) == len(got)
    # Each arm stops after the granule holding its third row, never reading on through
    # the busy key's rows to reach the next key: at most two granules an arm.
    assert kept.rows_read(sql, params) <= 2 * 2 * 1024


async def test_a_later_page_reads_from_the_granule_holding_its_position(tmp_path: Path) -> None:
    """Fails when a mention read's page past a row reads the key's rows before the row:
    each starts at the granule that holds it, so a read that reads on past the items it
    may not show pays for the rows past them alone."""
    kept = KeptCH(tmp_path, ddl("item_link_ends"))
    keys = sorted([key(ORG, PAY), key(ORG, BILLING)])
    # The first key in key order is mentioned by 20,000 items, the second by three.
    for k, n in zip(keys, (20_000, 3), strict=True):
        await kept.execute(_MENTIONS_INSERT, {"org": ORG, "k": k, "a": PAY, "n": n})
    sent: list[tuple[str, dict[str, Any]]] = []

    class Sent:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return await kept.query_all(sql, params)

    first = await link_store.mention_ends(ORG, keys[:1], ["docs"], limit=18_001, ch=kept)
    page = await link_store.mention_ends(
        ORG,
        keys,
        ["docs"],
        limit=64,
        after=first[-1],
        ch=Sent(),  # type: ignore[arg-type]
    )
    later = [f"kb://docs/{i:05}.md" for i in range(18_001, 18_065)]
    assert [r.owner_uri for r in page] == later
    examples = await link_store.mention_examples(
        ORG,
        keys,
        ["docs"],
        per_key=64,
        after={keys[0]: first[-1]},
        ch=Sent(),  # type: ignore[arg-type]
    )
    assert [r.owner_uri for r in examples if r.end_key == keys[0]] == later
    # A read from the key's start passes the 18,000 rows before the position; each of
    # these reads the granules from the one that holds it, whatever streams FINAL splits
    # them into.
    for sql, params in sent:
        assert kept.rows_read(sql, params) < 18_000


@pytest.fixture
def copies(shelf: Shelf, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Copies:
    """The mention reads as they run, on `item_link_ends` on clickhouse-local, over the
    desk's mirror and visibility check."""
    for module, reads in MENTION_READS.items():
        for name, read in reads.items():
            monkeypatch.setattr(module, name, read)
    kept = item_link_rows.kept(tmp_path)
    monkeypatch.setattr(link_store, "_default_client", lambda: kept)
    shelf.desk.scope.mirrors = ("mirror",)
    shelf.desk.scope.plan.sources = {("mirror", SOURCE_ID): "docs"}
    return Copies(shelf, kept)


class Copies:
    """Mirrored copies that mention an address, in the link table's key order."""

    def __init__(self, shelf: Shelf, kept: KeptCH) -> None:
        self.desk, self.kept = shelf.desk, kept

    async def mention(self, address: str, n: int) -> list[str]:
        """`n` copies of one source mentioning `address`, by their place in key order."""
        uris = [f"kb://docs/{i}.md#{SOURCE_ID}" for i in range(n)]
        for uri in uris:
            self.desk.tags[uri] = [f"source-id:{SOURCE_ID}"]
        rows = [item_link_rows.link(u, address, ns="mirror") for u in uris]
        await item_link_rows.insert(self.kept, "loom.item_links", rows)
        placed = await self.kept.query_all(
            "SELECT owner_uri FROM loom.item_link_ends FINAL WHERE end_key = {k:UInt64} "
            "ORDER BY end_key, other_key, namespace, owner_uri, asserter",
            {"k": key(ORG, address)},
        )
        return [str(r["owner_uri"]) for r in placed]

    async def drop(self, address: str, uris: list[str]) -> None:
        """Retract the links of `uris` to `address`, as if those copies did not exist."""
        rows = [item_link_rows.link(u, address, ns="mirror", version=2, removed=True) for u in uris]
        await item_link_rows.insert(self.kept, "loom.item_links", rows)


def _shown(uri: str) -> str:
    return uri.removesuffix(f"#{SOURCE_ID}")


async def test_a_copy_the_caller_may_not_read_takes_no_place_in_the_dry_run_read(
    copies: Copies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirrored copy the caller's check refuses fills one of the dry run's
    places: the answer then lists, counts and flags as it does where the copy does not
    exist, the first three copies the caller may read, so more may follow."""
    monkeypatch.setattr(entity_address_decide, "MENTIONS_READ", 3)
    monkeypatch.setattr(entity_address_decide, "RE_RESOLVED_SHOWN", 3)
    order = await copies.mention(PAY, 5)
    copies.desk.hidden.add(order[0])

    async def answer() -> tuple[list[str], int | None, bool]:
        got = await entity_decide.handle_entity_decide(_input())
        items = [r.item for r in got.re_resolved or ()]
        return items, got.re_resolved_total, got.re_resolved_capped

    refused = await answer()
    await copies.drop(PAY, order[:1])
    assert refused == await answer() == ([_shown(u) for u in order[1:4]], 2, True)


class Counted:
    """The kept database as the request's client counts it (`ch_request_cost`): each
    statement's summary folds into the bound request's work, and `sent` counts them all."""

    def __init__(self, kept: KeptCH) -> None:
        self.kept, self.sent = kept, 0

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        self.sent += 1
        rows = await self.kept.query_all(sql, params, **kw)
        summary = {"read_rows": 1000, "read_bytes": 64_000, "elapsed_ns": 2_000_000}
        request_work.note_ch_summary(summary)
        return rows


async def test_the_pages_a_refused_copy_costs_count_in_no_part_of_the_request(
    copies: Copies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the pages a dry run reads past a copy the caller may not read count in
    the request's work: its statements, rows, bytes and time are those of the same
    request where every copy is readable, though the read sent a page more."""
    monkeypatch.setattr(entity_address_decide, "MENTIONS_READ", 3)
    order = await copies.mention(PAY, 5)
    counted = Counted(copies.kept)
    monkeypatch.setattr(link_store, "_default_client", lambda: counted)

    async def work() -> tuple[tuple[int, int, int, float], int]:
        bag, sent = request_work.RequestWork(), counted.sent
        with request_work.bind(bag):
            await entity_decide.handle_entity_decide(_input())
        noted = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes, bag.ch_elapsed_ms)
        return noted, counted.sent - sent

    # The client counts a statement the request sends outside private work.
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        await counted.query_all("SELECT 1")
    assert bag.ch_statements == 1
    readable = await work()
    copies.desk.hidden.add(order[0])
    refused = await work()
    assert (readable[1], refused[1]) == (1, 2)
    assert refused[0] == readable[0]


async def test_a_copy_the_caller_may_not_read_takes_no_place_among_the_examples(
    shelf: Shelf, copies: Copies
) -> None:
    """Fails when the mirrored copies the caller's check refuses fill every place of a
    name-only end's example read: the end then shows no example, though a copy past
    them names it that the caller may read."""
    await shelf.suggest(PAY, BILLING)
    places = entity_link_reads.EXAMPLES_PER_KEY
    order = await copies.mention(PAY, places + 2)
    copies.desk.hidden.update(order[:places])
    [pair] = (await shelf.page()).pairs
    view = pair.right_view
    assert (view.example_namespace, view.example_item) == ("docs", _shown(order[places]))


async def test_an_example_read_doubles_its_page_until_an_item_the_caller_may_read(
    shelf: Shelf, copies: Copies, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a name-only end whose first copies the caller may not read stops short
    of the first one it may read, or reads on one fixed page after another: past its
    first page each reads twice the rows of the one before, up to the bound."""
    monkeypatch.setattr(entity_link_reads, "PAGE_ROWS_MIN", 2)
    monkeypatch.setattr(entity_link_reads, "EXAMPLE_PAGE_MAX", 4)
    sizes: list[int] = []
    read = link_store.mention_examples

    async def mention_examples(*args: Any, per_key: int, **kw: Any) -> Any:
        sizes.append(per_key)
        return await read(*args, per_key=per_key, **kw)

    monkeypatch.setattr(link_store, "mention_examples", mention_examples)
    await shelf.suggest(PAY, BILLING)
    refused = entity_link_reads.EXAMPLES_PER_KEY + 2 + 4 + 4  # the rows of four pages
    order = await copies.mention(PAY, refused + 2)
    copies.desk.hidden.update(order[:refused])
    [pair] = (await shelf.page()).pairs
    view = pair.right_view
    assert (view.example_namespace, view.example_item) == ("docs", _shown(order[refused]))
    assert sizes == [entity_link_reads.EXAMPLES_PER_KEY, 2, 4, 4, 4]


async def test_a_page_whose_example_read_runs_past_its_time_answers_the_rest(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a name-only end whose example read runs out of time refuses the page,
    which no `limit` then gets past: the end shows no example, `degraded` says so, and
    the page answers its pair and the cursor past it."""
    _slow_pages(monkeypatch, "mention_examples")
    mentions = [f"entity:service/m{i}" for i in range(2)]
    for m in mentions:
        await shelf.suggest(m, BILLING)
    uris = [f"kb://docs/{i}.md" for i in range(5)]
    shelf.desk.mention(mentions[0], *uris)
    shelf.desk.hidden.update(uris[:3])
    with degradations.scoped():
        first = await shelf.page(limit=1)
        assert degradations.current() == ["identity: mention_examples_unread"]
    [pair] = first.pairs
    view = pair.right_view
    assert (pair.right, view.example_item, view.example_namespace) == (mentions[0], None, None)
    rest = await shelf.page(limit=1, cursor=first.next_cursor)
    assert [p.right for p in rest.pairs] == mentions[1:]


async def test_a_history_page_whose_example_read_runs_past_its_time_answers_the_rest(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the first page of an address's history to an admin refuses, or reads as
    whole, when a suggested pair's name-only end runs its example read out of time: the
    end shows no example, `degraded` says so, and the page answers its decisions and
    suggestions."""
    made = "00000000-0000-4000-8000-000000000021"
    await shelf.decide("entity:service/n0", BILLING, made)
    await shelf.suggest(PAY, BILLING)
    uris = [f"kb://docs/{i}.md" for i in range(5)]
    shelf.desk.mention(PAY, *uris)
    shelf.desk.hidden.update(uris[:3])
    _slow_pages(monkeypatch, "mention_examples")
    with degradations.scoped():
        got = await entity_history.handle_entity_history(
            EntityHistoryInput(org=ORG, namespace=NS, entity=BILLING, limit=5)
        )
        assert degradations.current() == ["identity: mention_examples_unread"]
    assert [d.decision_id for d in got.address_decisions or []] == [made]
    [pair] = got.address_suggestions or []
    view = pair.right_view if pair.right == PAY else pair.left_view
    assert (pair.state, view.end, view.example_item, view.example_namespace) == (
        "open",
        "mention",
        None,
        None,
    )


async def test_a_decision_finds_its_pair_however_many_pairs_name_its_record(
    shelf: Shelf,
) -> None:
    # 5,001 pairs of the record with addresses that sort between its own and the mention's.
    await shelf.kept.execute(
        "INSERT INTO loom.entity_pairs (org, namespace, kind, left_address, right_address, "
        "pair_kind, state, opened_at, version) "
        "SELECT {org:String}, {ns:String}, 'service', {billing:String}, "
        "concat('entity:service/c', leftPad(toString(number), 5, '0')), 'mention_record', "
        "'open', now64(3), 1 FROM numbers(5001)",
        {"org": ORG, "ns": NS, "billing": BILLING},
    )
    made = "00000000-0000-4000-8000-000000000001"
    await shelf.decide(PAY, BILLING, made)
    again = await entity_decide.handle_entity_decide(_commit())
    assert (again.applied, again.decision_id) == (False, made)
    revoke = await entity_decide.handle_entity_decide(
        _commit("revoke").model_copy(update={"dry_run": True})
    )
    assert revoke.decision_id == made


async def test_a_decision_row_and_its_revoked_version_read_back_whole(shelf: Shelf) -> None:
    made, at = "00000000-0000-4000-8000-000000000002", datetime(2026, 5, 2, 9, 30, 0, 123000)
    row = entity_pairs.decision_row(
        ORG,
        NS,
        kind="service",
        left=A,
        right=B,
        decision_id=made,
        pair_kind="record_record",
        decision="different",
        keep="",
        reason="two services",
        actor="human:Ana@Example.com",
        source_class="asserted",
        person_keys=["pk-2", "pk-1", "pk-2"],
        decided_at=at,
        version=5,
    )
    await entity_pairs.insert([row])
    decided = PairRow(
        namespace=NS,
        kind="service",
        left=A,
        right=B,
        decision_id=made,
        pair_kind="record_record",
        state="different",
        name_score=0.0,
        shared_keys=(),
        co_mentions=0,
        person_keys=("pk-1", "pk-2"),
        keep="",
        reason="two services",
        opened_at=at,
        decided_at=at,
        revoked_at=None,
        version=5,
        actor="human:ana@example.com",
        source_class="asserted",
        revoked_by="",
        revoke_reason="",
    )
    read = await entity_pairs.by_decision_id(ORG, NS, made)
    assert read is not None and asdict(read) == asdict(decided)
    gone = datetime(2026, 5, 3, 8, 0, 0, 456000)
    await entity_pairs.insert(
        [
            entity_pairs.revoked_row(
                ORG, read, at=gone, by="human:Bo@Example.com", reason="one after all", version=6
            )
        ]
    )
    revoked = await entity_pairs.by_decision_id(ORG, NS, made)
    assert revoked is not None
    assert asdict(revoked) == asdict(decided) | {
        "revoked_at": gone,
        "revoked_by": "human:bo@example.com",
        "revoke_reason": "one after all",
        "version": 6,
    }


async def test_the_joined_read_serves_only_the_decisions_on_two_records(shelf: Shelf) -> None:
    await shelf.decide(PAY, BILLING, "00000000-0000-4000-8000-000000000003")
    left, right = pair_ends(A, BILLING)
    made = "00000000-0000-4000-8000-000000000004"
    row = entity_pairs.decision_row(
        ORG,
        NS,
        kind="service",
        left=left,
        right=right,
        decision_id=made,
        pair_kind="record_record",
        decision="same",
        keep=BILLING,
        reason="one service",
        actor="human:ana@example.com",
        source_class="asserted",
        person_keys=[],
        decided_at=T0,
        version=2,
    )
    await entity_pairs.insert([row])
    got = await entity_pairs.record_decisions_naming(ORG, "service", {NS: [BILLING]})
    assert [(d.decision_id, d.pair_kind) for d in got] == [(made, "record_record")]


async def test_the_history_of_an_address_pages_its_decisions_in_the_read(shelf: Shelf) -> None:
    ids = [f"00000000-0000-4000-8000-00000000001{i}" for i in range(3)]
    for i, made in enumerate(ids):
        await shelf.decide(f"entity:service/n{i}", BILLING, made, at=T0 + timedelta(days=i))
    await shelf.suggest("entity:service/n9", BILLING)
    # A suggestion row a failed commit left open, which the decision in force holds.
    await shelf.suggest("entity:service/n0", BILLING)
    seen: list[str] = []
    cursor = None
    while True:
        got = await entity_history.handle_entity_history(
            EntityHistoryInput(org=ORG, namespace=NS, entity=BILLING, limit=2, cursor=cursor)
        )
        seen += [d.decision_id for d in got.address_decisions or []]
        if cursor is None:
            assert [(p.right, p.state) for p in got.address_suggestions or []] == [
                ("entity:service/n0", "decided"),
                ("entity:service/n9", "open"),
            ]
        cursor = got.next_cursor
        if cursor is None:
            break
    assert seen == ids[::-1]
