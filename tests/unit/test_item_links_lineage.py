"""`item_links_write.assert_lineage_links`, the one writer of the decision relations: a
decision's whole set of lineage links replaces its live set, each row strong and declared
under the lineage asserter, with the writer's identity tuple; `erase` deletes every
version of each lineage key the write does not keep, ends first, whether this call or an
earlier one tombstoned it; the item cap holds; a set that does not fit its
decision raises; the gate refuses before any read; a mirror owner reads the collection's
registry. The flows run over the in-memory store of the link writer's tests; the delete
statements run on clickhouse-local too.

A defect these fail on: a lineage row settled lead or under another asserter; a call that
tombstones a key of another asserter or keeps a removed source live; an erase that leaves
a tombstone or an end row naming the removed item, or deletes a key still in the set; a
retry after a failed delete that finds nothing to delete; a cap that writes past the
limit or logs nothing."""

from __future__ import annotations

import logging
from collections.abc import Callable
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
    await item_links_write.assert_links(
        OWNER,
        [assertion(A, relation="mentions", from_address=DECISION)],
        asserters="person:ada",
        writer=LINEAGE,
    )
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
    assert gone == {OwnedKey(LINEAGE_ASSERTER, "decided_in", key(ORG, DECISION), key(ORG, B))}
    assert lineage.naming(B) == []
    assert sorted((r["asserter"], r["relation"], r["from_address"]) for r in lineage.held()) == [
        (LINEAGE_ASSERTER, "decided_in", A),
        (LINEAGE_ASSERTER, "revises", DECISION),
        (LINEAGE_ASSERTER, "supersedes", V2),
        ("person:ada", "mentions", DECISION),
    ]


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


async def test_erase_reaches_a_source_an_earlier_call_retired(lineage: Deleting) -> None:
    await _assert(*FULL)
    await _assert(*FULL[1:])
    assert lineage.owned()[("decided_in", A, DECISION)] == [0, 1]
    await _assert(*FULL[1:], erase=True)
    assert lineage.naming(A) == []
    assert len(lineage.held()) == 3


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
    sources = [LineageLink("decided_in", f"kb://docs/{n}.md", DECISION) for n in range(120)]
    with caplog.at_level(logging.WARNING, logger="loom.knowledge.item_links_write"):
        counts = await _assert(*sources)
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
