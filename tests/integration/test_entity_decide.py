"""`entity.decide` and `entity.history` against a live server and ClickHouse: a dry run
writes nothing, a commit lands its decision for the next read, a repeat and a repeated
revoke write nothing, a decision in force refuses its opposite, and the history pages
its lists by name, by prefix and namespace-wide. The store's listing reads are checked
on the live ClickHouse too. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth.jwt import mint_token
from server.core.ch import get_client
from server.memory.store import entity_identity as identity
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

# Above any version a write stamps now, as in test_entity_identity_reads.
_LATEST = 2**62


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


@pytest.fixture
async def admin(control_plane_url: str) -> AsyncIterator[Any]:
    """An Agent in a unique namespace of `test-org` with the admin role the op needs."""
    from loom import Agent

    ns = f"test-{os.urandom(4).hex()}"
    token = mint_token(
        subject="entity-admin",
        org="test-org",
        namespaces=[ns],
        roles=["admin"],
        ttl_seconds=3600,
    )
    async with Agent(
        org="test-org", namespace=ns, agent="test-agent", base_url=control_plane_url, api_key=token
    ) as a:
        yield a


async def _map(
    ch: Any, org: str, ns: str, *pairs: tuple[str, str], confidence: float = 1.0
) -> None:
    """Map rows, with the blocking keys a name a write stores is filed under."""
    await identity.insert_keys(ch, identity.key_rows(org, ns, [m for m, _ in pairs]))
    rows = [
        {
            "org": org,
            "namespace": ns,
            "mention_text": m,
            "canonical_text": c,
            "strategy": "variant" if m != c else "self",
            "confidence": confidence,
            "version": _LATEST,
        }
        for m, c in pairs
    ]
    await identity.insert_map_rows(ch, rows)


async def _decide(admin: Any, **fields: Any) -> dict[str, Any]:
    return await admin.call("entity.decide", **fields)


async def test_a_same_previews_lands_repeats_and_revokes(admin: Any, ch: Any) -> None:
    ns = admin.namespace
    await _map(
        ch, "test-org", ns, ("billing-svc", "billing-svc"), ("payments-ledger", "payments-ledger")
    )
    pair = {"decision": "same", "entity": "billing-svc", "other": "payments-ledger"}

    preview = await _decide(admin, **pair)
    assert preview["dry_run"] and not preview["applied"] and preview["decision_id"] is None
    assert preview["known"] == {"billing-svc": True, "payments-ledger": True}
    assert preview["next"] == "nothing written; send dry_run: false to record it"
    assert {m["name"] for m in preview["cluster_after"]["members"]} == {
        "billing-svc",
        "payments-ledger",
    }
    assert preview["cluster_after"]["display_name"] == "payments-ledger"
    assert preview["preview_incomplete"] == [] and preview["facts_by_name"] is not None

    with pytest.raises(Exception, match="reason"):
        await _decide(admin, **pair, dry_run=False)
    made = await _decide(admin, **pair, reason="the service was renamed", dry_run=False)
    assert made["applied"] and made["decision"]["decision"] == "same"
    decided = made["decision_id"]

    # the next read, on any replica, reads the decision
    history = await admin.call("entity.history", entity="billing-svc", decided_by="person")
    assert [d["decision_id"] for d in history["decisions"]] == [decided]
    assert history["entity"]["display_name"] == "payments-ledger"
    assert history["automatic_joins"] is None and history["upgrade_separated"] is None

    again = await _decide(admin, **pair, reason="again", dry_run=False)
    assert not again["applied"] and again["decision_id"] == decided
    assert again["next"] == f"already in force as {decided}; nothing to record"
    # the same decision with its names the other way round, keeping the same name
    swapped = await _decide(
        admin, decision="same", entity="payments-ledger", other="billing-svc", keep="entity"
    )
    assert swapped["decision_id"] == decided and not swapped["applied"]

    # a different across the same is refused, naming the decision to revoke
    with pytest.raises(Exception, match=decided):
        await _decide(admin, decision="different", entity="billing-svc", other="payments-ledger")

    revoked = await _decide(
        admin, decision="revoke", decision_id=decided, reason="wrong", dry_run=False
    )
    assert revoked["applied"] and revoked["decision"]["revoked_at"] is not None
    by_names = await _decide(
        admin,
        decision="revoke",
        entity="billing-svc",
        other="payments-ledger",
        reason="wrong",
        dry_run=False,
    )
    assert not by_names["applied"] and by_names["decision_id"] == decided
    # made again, it is the next decision
    remade = await _decide(admin, **pair, reason="renamed after all", dry_run=False)
    assert remade["applied"] and remade["decision_id"] != decided


async def test_refusals_say_what_to_send(admin: Any, ch: Any) -> None:
    ns = admin.namespace
    await _map(ch, "test-org", ns, ("issue-123", "issue-123"), ("issue-124", "issue-124"))
    with pytest.raises(Exception, match="allow_unknown"):
        await _decide(admin, decision="same", entity="issue-123", other="never-written")
    unknown = await _decide(
        admin, decision="same", entity="issue-123", other="never-written", allow_unknown=True
    )
    assert unknown["known"]["never-written"] is False and "unknown_name" in unknown["warnings"]
    # two names the identifier gate refuses: a warning on the dry run, refused to commit
    mismatch = await _decide(admin, decision="same", entity="issue-123", other="issue-124")
    assert "identifier_mismatch" in mismatch["warnings"]
    with pytest.raises(Exception, match="allow_identifier_mismatch"):
        await _decide(
            admin, decision="same", entity="issue-123", other="issue-124", reason="x", dry_run=False
        )
    with pytest.raises(Exception, match="no decision on these names"):
        await _decide(admin, decision="revoke", entity="issue-123", reason="x", dry_run=False)


async def test_history_pages_each_list_and_finds_names_by_prefix(admin: Any, ch: Any) -> None:
    ns = admin.namespace
    names = ["svc-billing", "svc-checkout", "svc-invoicing", "svc-ledger", "svc-refund"]
    await _map(ch, "test-org", ns, *((n, n) for n in names), ("payment-ledger", "payment-ledger"))
    await _map(ch, "test-org", ns, ("payment ledger", "payment-ledger"), confidence=0.93)
    for n in names[1:]:
        await _decide(
            admin, decision="same", entity=names[0], other=n, reason="one service", dry_run=False
        )

    seen: list[str] = []
    cursor = None
    while True:
        page = await admin.call("entity.history", only="decisions", limit=2, cursor=cursor)
        seen += [d["decision_id"] for d in page["decisions"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert len(seen) == len(set(seen)) == 4
    with pytest.raises(Exception, match="CURSOR_FILTERS_CHANGED"):
        first = await admin.call("entity.history", only="decisions", limit=2)
        await admin.call(
            "entity.history", decided_by="person", limit=2, cursor=first["next_cursor"]
        )

    joins = await admin.call("entity.history", only="automatic_joins")
    assert [(j["mention"], j["confidence_band"]) for j in joins["automatic_joins"]] == [
        ("payment ledger", "medium")
    ]
    by_entity = await admin.call("entity.history", entity="payment ledger")
    assert [j["canonical"] for j in by_entity["automatic_joins"]] == ["payment-ledger"]
    assert by_entity["entity"]["members_total"] == 2

    found = await admin.call("entity.history", prefix="SVC", only="matches")
    assert {m["name"] for m in found["matches"]} == set(names)
    # one cluster, shown under the name the newest `same` keeps
    assert {m["display_name"] for m in found["matches"]} == {names[-1]}
    assert all(m["members_total"] == len(names) for m in found["matches"])
    narrowed = await admin.call("entity.history", prefix="ledger")
    # a word of a name matches as its start does; decisions narrow to the names it matches
    assert {m["name"] for m in narrowed["matches"]} == {
        "svc-ledger",
        "payment-ledger",
        "payment ledger",
    }
    assert [d["names"] for d in narrowed["decisions"]] == [["svc-billing", "svc-ledger"]]


async def test_history_page_lists_one_row_per_decision_under_a_prefix(ch: Any) -> None:
    """The store's listing on a live ClickHouse: one row per decision, the row whose name
    the prefix matches (the smaller name when both do), paged by `(name, decision_id)`,
    and the `restored` pairs a `same` in force joins again."""
    org = unique_org("ehist")
    p = {"org": org, "namespace": "ns"}
    now = datetime.now(UTC)

    def rows(kind: str, entity: str, other: str, gate: str = "") -> list[dict[str, Any]]:
        return identity.decision_rows(
            **p,
            decision_id=str(uuid.uuid4()),
            kind=kind,
            entity=entity,
            other=other,
            gate_reason=gate,
            actor="human:ana",
            source_class="asserted",
            decided_at=now,
            version=1,
        )

    await identity.insert_decision_rows(
        ch,
        [
            *rows("upgrade_separated", "issue-123", "issue-124", "digit_runs"),
            *rows("upgrade_separated", "k8s/a.yaml", "x/k8s/a.yaml", "file_paths"),
            *rows("same", "issue-123", "issue-124"),
            *rows("different", "alpha", "beta"),
        ],
    )
    separated = await identity.history_page(
        ch,
        **p,
        kinds=["upgrade_separated"],
        prefix="issue",
        include_revoked=True,
        after=None,
        limit=10,
    )
    assert [(r.name, r.restored) for r in separated] == [("issue-123", True)]
    by_segment = await identity.history_page(
        ch,
        **p,
        kinds=["upgrade_separated"],
        prefix="k8",
        include_revoked=True,
        after=None,
        limit=10,
    )
    assert [r.name for r in by_segment] == ["k8s/a.yaml"]
    counts = await identity.history_counts(ch, **p, prefix=None, exclude_restored=True)
    assert counts == {"file_paths": 1}
    first = await identity.history_page(
        ch, **p, kinds=["same", "different"], prefix=None, include_revoked=True, after=None, limit=1
    )
    rest = await identity.history_page(
        ch,
        **p,
        kinds=["same", "different"],
        prefix=None,
        include_revoked=True,
        after=(first[0].name, first[0].decision_id),
        limit=10,
    )
    assert [r.name for r in [*first, *rest]] == ["alpha", "issue-123"]
    by_id = await identity.decision_by_id(ch, **p, decision_id=first[0].decision_id)
    assert by_id is not None and by_id.kind == "different"


async def test_a_preview_counts_what_the_decision_changes(admin: Any, ch: Any) -> None:
    """A `same` over two names that each hold a value of a single-valued relation lists the
    older value as no longer current; a `different` counts the rows stored under one name
    of the pair whose text names only the other."""
    await admin.memory.bulk_set(
        [
            {
                "memory_key": "old-job",
                "value": "sarah works at acme",
                "memory_type": "semantic",
                "entities": ["sarah", "acme"],
                "relations": [("sarah", "works_at", "acme")],
            },
            {
                "memory_key": "new-job",
                "value": "sarah chen works at globex",
                "memory_type": "semantic",
                "entities": ["sarah chen", "globex"],
                "relations": [("sarah chen", "works_at", "globex")],
            },
            {
                "memory_key": "residue",
                "value": "payments-ledger owns refunds",
                "memory_type": "semantic",
                "entities": ["billing-svc"],
            },
        ]
    )

    async def projected() -> bool:
        listed = await admin.call("facts.list", limit=50)
        return len(listed["rows"]) >= 2

    await eventually(projected, description="the triples projected")
    ns = admin.namespace
    await _map(
        ch,
        "test-org",
        ns,
        *((n, n) for n in ("sarah", "sarah chen", "billing-svc", "payments-ledger")),
    )
    joined = await _decide(admin, decision="same", entity="sarah", other="sarah chen")
    assert joined["preview_incomplete"] == []
    assert [
        (f["subject"], f["losing_value"], f["winning_value"])
        for f in joined["facts_no_longer_current"]
    ] == [("sarah", "acme", "globex")]
    assert joined["facts_no_longer_current_total"] == 1
    assert joined["facts_by_name"]["sarah"]["triples"] == 1
    apart = await _decide(
        admin, decision="different", entity="billing-svc", other="payments-ledger"
    )
    assert apart["rows_not_separated"] == 1 and apart["preview_incomplete"] == []
