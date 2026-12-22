# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""`search.query`'s catalogue usage prior on the test's own ClickHouse, through the real
HTTP router in this process on a server that requires a token
(`tests/integration/_archived.py`): a card the caller fetched at its address in the last
30 days rises among the cards it is shown, and no other read moves it: not another
subject's, not one in another org, not one of another kind or from before the window, not
one the subject made for a person, an audience or a bot, and not a fetch another party
made under the subject, which leaves no receipt.
The statement that counts the reads names only the cards the caller is shown, never one
of a namespace it does not read. A card the query names stays first. With receipts off,
with the weight at 0 and for a request another party makes for the subject, nothing is
read and the order is the one with no prior."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._archived import post, served, token  # noqa: F401 — fixture reuse
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

DESCRIPTION = "Quarterly ledger review notes kept by the finance team."
NAMES = ("ledger-notes", "ledger-plans", "ledger-specs", "ledger-calls", "ledger-mail")
HIDDEN = "ledger-board"  # a card of a namespace the caller does not read
QUERY = "quarterly ledger review"
USAGE_TAG = "search.catalog.usage"


async def _source(org: str, ns: str, name: str) -> None:
    from server.knowledge.app import catalog_admin
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    src = KnowledgeSource(
        org=org,
        namespace=ns,
        name=name,
        kind="notion",
        source_id=str(uuid.uuid4()),
        created_at=datetime.now(UTC).replace(microsecond=0),
        active=True,
    )
    await sources.insert_source(src)
    await catalog_admin.insert_add_card(src, {"description": DESCRIPTION})


async def _world(org: str, ns: str, other: str) -> None:
    from server.knowledge.app import catalog_section

    for name in NAMES:
        await _source(org, ns, name)
    await _source(org, other, HIDDEN)
    assert await catalog_section.refresh_index(org, ns)
    assert await catalog_section.refresh_index(org, other)


def _read(ch: Any, org: str, ns: str, name: str, actor: str, n: int, **over: Any) -> None:
    """`n` receipts of a whole read of the source card `name`, one request each."""
    row = {
        "ts": datetime.now(UTC) - timedelta(days=1),
        "org": org,
        "namespace": ns,
        "kind": "catalog_card",
        "item_key": f"source:{name}",
        "operation": "knowledge.get",
        "actor": actor,
    } | over
    rows = [[*row.values(), f"req-{uuid.uuid4().hex}"] for _ in range(n)]
    ch.insert("loom.read_receipts", rows, column_names=[*row, "request_id"])


def _usage_reads(ch: Any, org: str) -> list[str]:
    """The statements that counted the card reads of `org`, as the log holds them, with
    their parameters in place."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    rows = ch.query(
        "SELECT query FROM system.query_log WHERE type = 'QueryFinish'"
        " AND event_date >= yesterday() AND position(log_comment, {tag:String}) > 0"
        " AND position(query, {org:String}) > 0 ORDER BY event_time_microseconds",
        parameters={"tag": USAGE_TAG, "org": org},
    ).result_rows
    return [str(q) for (q,) in rows]


def _fetch_receipts(ch: Any, org: str) -> dict[str, int]:
    """The `catalog_card` receipts of `org` the server wrote for fetches (`_read`'s rows
    left out), by the user each is filed for."""
    rows = ch.query(
        "SELECT user_id, count() FROM loom.read_receipts WHERE org = {org:String}"
        " AND kind = 'catalog_card' AND NOT startsWith(request_id, 'req-') GROUP BY user_id",
        parameters={"org": org},
    ).result_rows
    return {str(user): int(n) for user, n in rows}


async def _fetch(client: Any, bearer: str, org: str, ns: str, name: str, n: int) -> None:
    """`n` whole reads of the source card `name` at its address."""
    address = {"org": org, "namespace": ns, "source_uri": f"catalog://{ns}/{name}"}
    for _ in range(n):
        r = await post(client, bearer, "knowledge.get", address)
        assert r.status_code == 200 and r.json()["found"] is True, r.text[:300]


async def _names(client: Any, bearer: str, org: str, ns: str, query: str = QUERY) -> list[str]:
    r = await post(client, bearer, "search.query", {"org": org, "namespace": ns, "query": query})
    assert r.status_code == 200, r.text[:300]
    return [h["name"] for h in r.json()["catalog"]["results"]]


@pytest.fixture
def prior(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The prior at its ceiling, and every card the query shares a trigram with a hit."""
    from server.settings import settings

    monkeypatch.setattr(settings, "search_catalog_usage_prior_weight", 0.06)
    monkeypatch.setattr(settings, "mcp_loom_search_catalog_min_similarity", 0.0)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    return settings


async def test_only_the_callers_own_reads_of_a_card_it_is_shown_lift_it(
    served: Any, mint_test_token: Any, ch_client: Any, prior: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import instances

    org, tag = unique_org("catalog-usage"), uuid.uuid4().hex[:6]
    ns, other = f"usage-{tag}", f"usage-other-{tag}"
    await _world(org, ns, other)
    viewer = token(mint_test_token, org, [ns], "viewer")
    subject = f"viewer-{ns}@example.com"
    baseline = await _names(served, viewer, org, ns)
    assert sorted(baseline) == sorted(NAMES), baseline
    last = baseline[-1]
    [statement] = _usage_reads(ch_client, org)
    assert all(f"source:{name}" in statement for name in NAMES), statement
    assert HIDDEN not in statement and other not in statement

    # Reads that are not the caller's own, in its window, of this card move nothing.
    _read(ch_client, org, ns, last, "someone-else@example.com", 5)
    _read(ch_client, unique_org("catalog-usage-foreign"), ns, last, subject, 5)
    _read(ch_client, org, ns, last, subject, 5, ts=datetime.now(UTC) - timedelta(days=31))
    _read(ch_client, org, ns, last, subject, 5, kind="document")
    _read(ch_client, org, ns, last, subject, 5, person="unmapped:U0ACME42")
    _read(ch_client, org, ns, last, subject, 5, audience=["group:acme"])
    _read(ch_client, org, ns, last, subject, 5, bot="bot:helper")
    _read(ch_client, org, other, HIDDEN, subject, 5)
    assert await _names(served, viewer, org, ns) == baseline

    # A token pinned to one end user fetches the card under the subject: no receipt. The
    # caller's own fetches of the card at its address are counted.
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _migration: True)
    pinned = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject=subject, read_user_id="u-1"
    )
    await _fetch(served, pinned, org, ns, last, 3)
    await _fetch(served, viewer, org, ns, last, 3)

    async def lifted() -> list[str] | None:
        names = await _names(served, viewer, org, ns)
        return names if names.index(last) < baseline.index(last) else None

    moved = await eventually(lifted, interval=0.5, description="the caller's reads land")
    assert sorted(moved) == sorted(baseline)
    assert all(HIDDEN not in q for q in _usage_reads(ch_client, org))

    # The process's read batch sends rows in the order they were queued: once the caller's
    # three receipts are in, a receipt of the pinned token's earlier fetches would be too.
    async def own_three() -> dict[str, int] | None:
        held = _fetch_receipts(ch_client, org)
        return held if held.get("-", 0) >= 3 else None

    landed = await eventually(own_three, interval=0.5, description="the caller's receipts land")
    assert landed == {"-": 3}


async def test_a_card_the_query_names_stays_first_and_nothing_is_read_without_the_prior(
    served: Any, mint_test_token: Any, ch_client: Any, prior: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, tag = unique_org("catalog-usage-bound"), uuid.uuid4().hex[:6]
    ns, other = f"usage-{tag}", f"usage-other-{tag}"
    await _world(org, ns, other)
    viewer = token(mint_test_token, org, [ns], "viewer")
    subject = f"viewer-{ns}@example.com"
    baseline = await _names(served, viewer, org, ns)
    named = baseline[-1]
    for name in NAMES:
        if name != named:
            _read(ch_client, org, ns, name, subject, 20)
    assert (await _names(served, viewer, org, ns, named))[0] == named
    asked = len(_usage_reads(ch_client, org))

    monkeypatch.setattr(prior, "read_receipts_enabled", False)
    assert await _names(served, viewer, org, ns) == baseline
    monkeypatch.setattr(prior, "read_receipts_enabled", True)
    monkeypatch.setattr(prior, "search_catalog_usage_prior_weight", 0.0)
    assert await _names(served, viewer, org, ns) == baseline
    monkeypatch.setattr(prior, "search_catalog_usage_prior_weight", 0.06)
    # A token pinned to one end user reads as that user: its subject's reads are not its.
    pinned = mint_test_token(
        org=org, namespaces=[ns], roles=["viewer"], subject=subject, read_user_id="u-1"
    )
    assert sorted(await _names(served, pinned, org, ns)) == sorted(NAMES)
    assert len(_usage_reads(ch_client, org)) == asked
