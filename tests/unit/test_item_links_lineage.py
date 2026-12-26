"""`item_links_write.assert_lineage_links`, the one writer of the decision relations: a
decision's whole set of lineage links replaces its live set, each row strong and declared
under the lineage asserter, with the writer's identity tuple; `erase` deletes, ends
first, every version of each lineage key the decision holds that the write does not keep
(outside the set, or dropped from it by the item cap or a check), whether this call or an
earlier one tombstoned it and whatever identity and revision wrote it, and no other
asserter's row; the item cap holds; a set that does not fit its decision raises; the gate
refuses before any read; a mirror owner reads the collection's registry. The flows run
over the in-memory store of the link writer's tests; the delete statements run on
clickhouse-local too.

A defect these fail on: a lineage row settled lead or under another asserter; a call that
tombstones a key of another asserter or keeps a removed source live; a retry after a
failed delete that finds nothing to delete; a cap that writes past the limit or logs
nothing. An erase defect they fail on: one that leaves a tombstone or an end row naming
the removed item; one that leaves a key the cap or a check drops from the set, a key whose
ends kept links still name, or a key whose rows another identity or revision wrote or
tombstoned; one that deletes a version of a key the write keeps or of a declarer's link,
live or retracted; one that names a key the decision never held."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from server.auth.machines import ROLLOUT_INCOMPLETE
from server.core import governance_journal
from server.core.errors import OverloadedError
from server.core.governance_journal import GovernanceBypass
from server.knowledge.app import item_links_write
from server.knowledge.app.item_links_write import assert_lineage_links
from server.knowledge.domain.addresses import decision_address, key
from server.knowledge.domain.item_links import (
    LINEAGE_ASSERTER,
    STATED_ASSERTER,
    Authority,
    Basis,
    ItemRef,
    LineageLink,
    LinkAssertion,
    OwnedKey,
    Writer,
    check_lineage,
)
from server.knowledge.store import item_links as store
from server.settings import settings
from tests.fixtures.links.relation_seed_world import world
from tests.unit import item_link_rows
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_item_links_write import NS, ORG, Store, assertion
from tests.unit.test_item_links_write import links as links  # the fixture

DECISION = decision_address(NS, "db-choice")
V1, V2, V3 = (decision_address(NS, "db-choice", v) for v in ("v1", "v2", "v3"))
EARLIER = decision_address("team", "db-choice")
A, B = "kb://docs/a.md", "kb://docs/b.md"
OWNER = ItemRef(ORG, NS, DECISION, revision=1)
LINEAGE = Writer(
    actor="ops@example.com",
    source_class="derived",
    agent="lineage",
    user_id="ada@example.com",
    session_id="s1",
)
FULL = (
    LineageLink("decided_in", A, DECISION),
    LineageLink("decided_in", B, DECISION),
    LineageLink("supersedes", V2, V1),
    LineageLink("revises", DECISION, EARLIER),
)


class Deleting(Store):
    """The in-memory store with the lineage erase: every version of each owned key,
    in the call order the store keeps; `fail_deletes` counts down to a failed one."""

    def __init__(self) -> None:
        super().__init__()
        self.deletes: list[tuple[str, str, frozenset[OwnedKey]]] = []
        self.fail_deletes = 0

    async def delete_owned_keys(
        self, org: str, namespace: str, owner_uri: str, keys: list[OwnedKey], **_: Any
    ) -> None:
        if self.fail_deletes:
            self.fail_deletes -= 1
            raise ConnectionError("store unavailable")
        gone = frozenset(keys)
        self.deletes.append((namespace, owner_uri, gone))
        self.links = [
            r
            for r in self.links
            if (r["org"], r["namespace"], r["owner_uri"]) != (org, namespace, owner_uri)
            or OwnedKey(r["asserter"], r["relation"], r["to_key"], r["from_key"]) not in gone
        ]

    def owned(self, namespace: str = NS) -> dict[tuple[str, str, str], list[int]]:
        """Every version of the decision's rows by (relation, from, to): its `removed`s."""
        out: dict[tuple[str, str, str], list[int]] = {}
        for r in self.links:
            if (r["namespace"], r["owner_uri"]) == (namespace, DECISION):
                out.setdefault((r["relation"], r["from_address"], r["to_address"]), []).append(
                    r["removed"]
                )
        return out

    def held(self, namespace: str = NS) -> list[dict[str, Any]]:
        """The decision's live rows, each key once."""
        return [
            r
            for r in self.newest_links().values()
            if (r["namespace"], r["owner_uri"]) == (namespace, DECISION) and not r["removed"]
        ]

    def naming(self, address: str) -> list[dict[str, Any]]:
        return [r for r in self.links if address in (r["from_address"], r["to_address"])]


@pytest.fixture
def lineage(links: Store, monkeypatch: pytest.MonkeyPatch) -> Deleting:
    deleting = Deleting()
    deleting.install(monkeypatch)
    monkeypatch.setattr(store, "delete_owned_keys", deleting.delete_owned_keys)
    return deleting


async def _assert(
    *links: LineageLink, owner: ItemRef = OWNER, erase: bool = False
) -> item_links_write.WriteCounts:
    return await assert_lineage_links(owner, links, writer=LINEAGE, erase=erase)


def _decided_in(sources: Iterable[str]) -> list[LineageLink]:
    return [LineageLink("decided_in", source, DECISION) for source in sources]


def _lineage_key(link: LineageLink) -> OwnedKey:
    """The key of the lineage asserter's row for `link`."""
    return OwnedKey(
        LINEAGE_ASSERTER, link.relation, key(ORG, link.to_address), key(ORG, link.from_address)
    )


async def _declared(asserter: str, to: str) -> None:
    """`asserter` declares a `mentions` link from the decision to `to`."""
    declared = assertion(to, relation="mentions", from_address=DECISION, asserter=asserter)
    await item_links_write.assert_links(OWNER, [declared], asserters=asserter, writer=LINEAGE)


async def _declared_and_retracted(asserter: str, to: str) -> None:
    """`asserter` declares a `mentions` link from the decision to `to`, then retracts it."""
    await _declared(asserter, to)
    await item_links_write.assert_links(OWNER, [], asserters=asserter, writer=LINEAGE)


async def test_a_decisions_lineage_is_written_strong_and_declared_under_its_asserter(
    lineage: Deleting,
) -> None:
    counts = await _assert(*FULL)
    assert (counts.written, counts.refused, counts.capped) == (4, {}, 0)
    rows = {(r["relation"], r["from_address"], r["to_address"]): r for r in lineage.links}
    assert sorted(rows) == sorted(
        (link.relation, link.from_address, link.to_address) for link in FULL
    )
    for (relation, start, end), r in rows.items():
        assert (r["authority"], r["basis"], r["authority_rule"], r["asserter"]) == (
            "strong",
            "declared",
            f"relation:{relation}",
            LINEAGE_ASSERTER,
        )
        assert (r["owner_uri"], r["from_key"], r["to_key"]) == (
            DECISION,
            key(ORG, start),
            key(ORG, end),
        )
        assert (r["actor"], r["agent"], r["user_id"], r["session_id"], r["source_class"]) == (
            "ops@example.com",
            "lineage",
            "ada@example.com",
            "s1",
            "derived",
        )
    mark = lineage.mark()
    assert (await _assert(*FULL)).written == 0
    assert lineage.since(mark) == []  # the same set writes nothing


async def test_a_call_without_a_source_tombstones_its_key_and_erase_deletes_it(
    lineage: Deleting,
) -> None:
    await _assert(*FULL)
    # Another writer's row on the decision is never the lineage writer's.
    await _declared("person:ada", A)
    without_b = [link for link in FULL if link.from_address != B]
    counts = await _assert(*without_b)
    assert (counts.written, counts.retracted) == (0, 1)
    owned = lineage.owned()
    assert owned[("decided_in", B, DECISION)] == [0, 1]
    assert all(removed == [0] for k, removed in owned.items() if k[1] != B)
    assert lineage.deletes == []

    counts = await _assert(*without_b, erase=True)
    assert (counts.written, counts.retracted) == (0, 0)
    [(namespace, owner, gone)] = lineage.deletes
    assert (namespace, owner) == (NS, DECISION)
    assert gone == set(map(_lineage_key, _decided_in([B])))
    assert lineage.naming(B) == []
    assert sorted((r["asserter"], r["relation"], r["from_address"]) for r in lineage.held()) == [
        (LINEAGE_ASSERTER, "decided_in", A),
        (LINEAGE_ASSERTER, "revises", DECISION),
        (LINEAGE_ASSERTER, "supersedes", V2),
        ("person:ada", "mentions", DECISION),
    ]


async def test_erase_leaves_every_version_of_a_link_a_declarer_retracted(
    lineage: Deleting,
) -> None:
    """A declarer's link on the decision keeps its row and its tombstone once the declarer
    retracts it, though it names the source the erase drops: only the lineage asserter's
    keys are the erase's to delete."""
    await _assert(*FULL)
    await _declared_and_retracted("person:bob", A)
    await _assert(*FULL[1:], erase=True)
    [(_, _, gone)] = lineage.deletes
    assert gone == set(map(_lineage_key, _decided_in([A])))
    assert lineage.owned() == {
        ("decided_in", B, DECISION): [0],
        ("supersedes", V2, V1): [0],
        ("revises", DECISION, EARLIER): [0],
        ("mentions", DECISION, A): [0, 1],
    }


@pytest.mark.parametrize(
    ("before", "after", "dropped"),
    [
        # a rewired chain: V3 -> V2 and V2 -> V1 name both ends of V3 -> V1 under its relation
        (
            (*FULL, LineageLink("supersedes", V3, V1)),
            (*FULL, LineageLink("supersedes", V3, V2)),
            LineageLink("supersedes", V3, V1),
        ),
        # `restates` in place of `revises`: the kept link has both ends of the dropped one
        (
            FULL,
            (*FULL[:3], LineageLink("restates", DECISION, EARLIER)),
            LineageLink("revises", DECISION, EARLIER),
        ),
    ],
    ids=["rewired", "relabelled"],
)
async def test_erase_deletes_a_dropped_key_whose_ends_kept_links_still_name(
    lineage: Deleting,
    before: tuple[LineageLink, ...],
    after: tuple[LineageLink, ...],
    dropped: LineageLink,
) -> None:
    """The erase compares whole keys, not the ends or relation a kept key shares."""
    await _assert(*before)
    await _assert(*after, erase=True)
    [(_, _, gone)] = lineage.deletes
    assert gone == {_lineage_key(dropped)}
    assert lineage.owned() == {
        (link.relation, link.from_address, link.to_address): [0] for link in after
    }


async def test_an_empty_set_retracts_the_whole_lineage(lineage: Deleting) -> None:
    await _assert(*FULL)
    counts = await _assert()
    assert (counts.written, counts.retracted) == (0, 4)
    assert lineage.held() == [] and lineage.deletes == []


async def test_a_retry_after_a_failed_delete_deletes_the_tombstoned_key(
    lineage: Deleting,
) -> None:
    await _assert(*FULL)
    lineage.fail_deletes = 1
    with pytest.raises(ConnectionError):
        await _assert(*FULL[1:], erase=True)
    assert lineage.owned()[("decided_in", A, DECISION)] == [0, 1]
    await _assert(*FULL[1:], erase=True)
    assert lineage.naming(A) == []


async def test_erase_reaches_a_source_other_identities_wrote_and_retired(lineage: Deleting) -> None:
    await _assert(*FULL)
    # another actor's call retires A: its tombstone names that actor
    await assert_lineage_links(OWNER, FULL[1:], writer=replace(LINEAGE, actor="ops2@example.com"))
    assert [(r["removed"], r["actor"]) for r in lineage.links if r["from_address"] == A] == [
        (0, "ops@example.com"),
        (1, "ops2@example.com"),
    ]
    # the erasing call runs at a later revision of the decision, under a writer that differs
    # from both of A's rows in every identity column
    other = Writer(
        actor="ops3@example.com",
        source_class="imported",
        agent="lineage-2",
        user_id="bob@example.com",
        session_id="s2",
    )
    await assert_lineage_links(replace(OWNER, revision=2), FULL[1:], writer=other, erase=True)
    assert lineage.naming(A) == []
    assert len(lineage.held()) == 3


async def test_erase_deletes_the_decisions_keys_the_cap_cuts_a_restated_tombstone_among_them(
    lineage: Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_per_item_max", 100)
    # a declarer's retracted link takes no room under the cap; it is written first, since
    # once the lineage fills the cap a declarer's write finds no room
    old = [f"kb://docs/{n}.md" for n in range(100)]
    await _declared_and_retracted("person:bob", old[0])
    await _assert(*_decided_in(old))
    await _assert(*_decided_in(old[1:]))  # tombstones old[0]
    # a declarer's live link takes the place old[0]'s tombstone freed: the lineage has
    # room for 99
    await _declared("person:ada", old[99])
    new = [f"kb://docs/new-{n}.md" for n in range(5)]
    # 105 links: the cap keeps the first 99 and cuts old[96:], held live; old[0], stated
    # again over its tombstone; and new[4], never held
    wanted = [*new[:4], *old[1:], old[0], new[4]]
    counts = await _assert(*_decided_in(wanted), erase=True)
    assert (counts.written, counts.retracted, counts.capped) == (4, 4, 6)
    [(_, _, gone)] = lineage.deletes
    assert gone == set(map(_lineage_key, _decided_in([old[0], *old[96:]])))
    # the erased keys leave no row, each kept key keeps the one version written for it,
    # and the declared links, which name erased sources, keep every version
    assert lineage.owned() == {
        **{("decided_in", s, DECISION): [0] for s in wanted[:99]},
        ("mentions", DECISION, old[99]): [0],
        ("mentions", DECISION, old[0]): [0, 1],
    }


async def test_erase_deletes_the_decisions_keys_a_check_refuses_a_restated_tombstone_among_them(
    lineage: Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check drops a link the decision holds once the check's rule changes; here the
    address check refuses, on the erasing call, B, held live; A, stated again over its
    tombstone; and `c`, never held."""
    c = "kb://docs/c.md"
    await _assert(*FULL)
    await _assert(*FULL[1:])  # tombstones A
    stored = item_links_write.stored_address

    def refusing(raw: str) -> tuple[str, bool]:
        if raw in (A, B, c):
            raise ValueError("address refused")
        return stored(raw)

    monkeypatch.setattr(item_links_write, "stored_address", refusing)
    counts = await _assert(*FULL, *_decided_in([c]), erase=True)
    assert (counts.written, counts.retracted, counts.invalid) == (0, 1, 3)
    [(_, _, gone)] = lineage.deletes
    assert gone == set(map(_lineage_key, _decided_in([A, B])))
    assert lineage.owned() == {("supersedes", V2, V1): [0], ("revises", DECISION, EARLIER): [0]}


async def test_erase_keeps_every_version_of_a_key_the_write_keeps(lineage: Deleting) -> None:
    """A source an earlier call tombstoned and this one states again keeps every version:
    its first row, its tombstone and the row this call writes. Only the source left out
    is deleted."""
    await _assert(*FULL)
    await _assert(*FULL[1:])  # tombstones A
    counts = await _assert(*(link for link in FULL if link.from_address != B), erase=True)
    assert (counts.written, counts.retracted) == (1, 1)
    [(_, _, gone)] = lineage.deletes
    assert gone == set(map(_lineage_key, _decided_in([B])))
    assert lineage.owned() == {
        ("decided_in", A, DECISION): [0, 1, 0],
        ("supersedes", V2, V1): [0],
        ("revises", DECISION, EARLIER): [0],
    }
    assert sorted(r["from_address"] for r in lineage.held()) == sorted([A, V2, DECISION])


async def test_an_empty_erase_after_earlier_tombstones_leaves_no_row(lineage: Deleting) -> None:
    newer = LineageLink("supersedes", V3, V2)
    await _assert(*FULL, newer)
    await _assert(*FULL[1:], newer)  # a source gone
    await _assert(*FULL[1:])  # a version gone
    assert sorted(lineage.owned().values()) == [[0], [0], [0], [0, 1], [0, 1]]
    await _assert(erase=True)
    assert lineage.owned() == {}
    assert lineage.links == []


async def test_a_path_change_erases_the_old_namespaces_rows(lineage: Deleting) -> None:
    await _assert(*FULL)
    moved = decision_address("ops", "db-choice")
    await _assert(owner=OWNER, erase=True)
    await assert_lineage_links(
        ItemRef(ORG, "ops", moved, revision=1),
        [LineageLink("decided_in", A, moved)],
        writer=LINEAGE,
    )
    assert [r for r in lineage.links if r["namespace"] == NS] == []
    assert [(r["namespace"], r["owner_uri"]) for r in lineage.links] == [("ops", moved)]


async def test_links_past_the_cap_are_counted_and_logged(
    lineage: Deleting, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "knowledge_links_per_item_max", 100)
    with caplog.at_level(logging.WARNING, logger="loom.knowledge.item_links_write"):
        counts = await _assert(*_decided_in(f"kb://docs/{n}.md" for n in range(120)))
    assert (counts.written, counts.capped) == (100, 20)
    assert len(lineage.held()) == 100
    [warning] = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert DECISION in warning.getMessage() and " 20 " in warning.getMessage()


@pytest.mark.parametrize(
    ("owner", "link"),
    [
        (V1, LineageLink("decided_in", A, V1)),
        (A, LineageLink("decided_in", B, A)),
        (DECISION, LineageLink("decided_in", A, EARLIER)),
        (DECISION, LineageLink("decided_in", V1, DECISION)),
        (DECISION, LineageLink("supersedes", V2, decision_address(NS, "other", "v1"))),
        (DECISION, LineageLink("supersedes", V2, DECISION)),
        (DECISION, LineageLink("supersedes", V2, V2)),
        (DECISION, LineageLink("revises", DECISION, DECISION)),
        (DECISION, LineageLink("revises", DECISION, decision_address("team", "x", "v1"))),
        (DECISION, LineageLink("restates", EARLIER, DECISION)),
        (DECISION, LineageLink("fixes", A, DECISION)),  # type: ignore[arg-type]
    ],
)
async def test_a_link_that_does_not_fit_its_decision_raises(
    lineage: Deleting, owner: str, link: LineageLink
) -> None:
    with pytest.raises(ValueError, match="lineage"):
        check_lineage(owner, [link])
    with pytest.raises(ValueError, match="lineage"):
        await assert_lineage_links(ItemRef(ORG, NS, owner, revision=1), [link], writer=LINEAGE)
    assert lineage.calls == []


async def test_before_the_gate_it_refuses_and_writes_nothing(
    lineage: Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    with pytest.raises(OverloadedError) as refused:
        await _assert(*FULL, erase=True)
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert str(refused.value) == ROLLOUT_INCOMPLETE
    assert lineage.calls == [] and lineage.deletes == []


async def test_a_mirror_owner_reads_its_collections_registry(
    lineage: Deleting, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []

    async def registry(org: str, namespace: str) -> Any:
        asked.append(namespace)
        return world()

    monkeypatch.setattr(item_links_write, "load_relations", registry)
    mirror = ItemRef(ORG, "pub-mirror", DECISION, revision=1, registry_namespace=NS)
    counts = await _assert(*FULL, owner=mirror)
    assert (counts.written, asked) == (4, [NS])
    assert len(lineage.held(namespace="pub-mirror")) == 4


async def test_a_declaration_under_a_decision_relation_is_refused(lineage: Deleting) -> None:
    counts = await item_links_write.assert_links(
        OWNER,
        [LinkAssertion("supersedes", V2, V1, Basis.DECLARED, Authority.LEAD, "person:ada")],
        asserters="person:ada",
        writer=LINEAGE,
    )
    assert (counts.refused, counts.written) == ({"relation_reserved": 1}, 0)
    assert lineage.links == []


# ---- the delete statements on clickhouse-local ----


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_erase_deletes_every_version_of_its_keys_ends_first(
    tmp_path: Path, census_guard: Callable[[Any], None]
) -> None:
    """The deletes run inside `store.derived` under the strict guard, whatever path the
    caller holds, and the same statements outside it raise."""
    ch = item_link_rows.kept(tmp_path)
    removed = item_link_rows.link(DECISION, A, asserter=LINEAGE_ASSERTER, relation="decided_in")
    rows = [
        removed,
        {**removed, "version": 2, "removed": 1, "removed_at": item_link_rows.AT},
        item_link_rows.link(DECISION, B, asserter=LINEAGE_ASSERTER, relation="decided_in"),
        # the same key under another asserter, owner or namespace stays
        item_link_rows.link(DECISION, A, relation="decided_in"),
        item_link_rows.link(EARLIER, A, asserter=LINEAGE_ASSERTER, relation="decided_in"),
        item_link_rows.link(
            DECISION, A, ns="team", asserter=LINEAGE_ASSERTER, relation="decided_in"
        ),
    ]
    await item_link_rows.insert(ch, "loom.item_links", rows)
    statements: list[str] = []
    census_guard(ch)
    execute = ch.execute

    async def recorded(sql: str, params: dict[str, Any] | None = None, **kw: Any) -> int:
        statements.append(sql)
        return await execute(sql, params, **kw)

    ch.execute = recorded  # type: ignore[method-assign]
    gone = OwnedKey(LINEAGE_ASSERTER, "decided_in", removed["to_key"], removed["from_key"])
    # a caller's path that holds no link table
    with governance_journal.not_journalled("decision.purge"):
        await store.delete_owned_keys(ORG, NS, DECISION, [gone], ch=ch)
    assert [s.split(" WHERE ")[0] for s in statements] == [
        "DELETE FROM loom.item_link_ends",
        "DELETE FROM loom.item_links",
    ]
    for sql in statements:
        with pytest.raises(GovernanceBypass):
            governance_journal.observe_statement(sql)

    left = await ch.query_all(
        "SELECT namespace, owner_uri, asserter, to_address FROM loom.item_links "
        "ORDER BY namespace, owner_uri, asserter, to_address"
    )
    # `link` writes the owner's canonical address as the from end, `to` as the to end
    assert [tuple(r.values()) for r in left] == [
        ("pub", DECISION, LINEAGE_ASSERTER, B),
        ("pub", DECISION, STATED_ASSERTER, A),
        ("pub", EARLIER, LINEAGE_ASSERTER, A),
        ("team", DECISION, LINEAGE_ASSERTER, A),
    ]
    ends = await ch.query_all(
        "SELECT namespace, owner_uri, asserter, end_address FROM loom.item_link_ends "
        "ORDER BY namespace, owner_uri, asserter, end_address"
    )
    assert [tuple(r.values()) for r in ends] == [
        (ns, owner, asserter, end)
        for ns, owner, asserter, to in [tuple(r.values()) for r in left]
        for end in sorted([to, owner])
    ]
