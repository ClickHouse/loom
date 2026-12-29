"""A decision stated in two link scopes on the real schema: two namespaces, each in the
other's default answer set, mine the same decision from their own documents. Each holds
its own decision with its own source alone, never merged, and the one said later owns
one `restates` link to the other; a reader of one namespace resolves only its decision,
so the link, whose ends are both decisions, is served to a reader of both alone. The
owner retired with its document, and revived when the document is back, still holds the
link.

Documents, mining and reads run in-process with the fleet gates open, the link writers'
too, and the default answer sets stand in for the stored settings. Skips without
LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import uuid
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.knowledge.domain.addresses import canonical, decision_address
from tests.integration import _lineage as lineage
from tests.integration import _versions as v
from tests.integration._resources import granted_to_everyone, unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def scopes(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, str]:
    """A fresh org and two namespaces, each in the other's default answer set and the first
    granted to everyone, with this process's client connected, the fake model chosen on
    purpose, and every live server past the lineage marks and running the link writers."""
    from server.core.ch import get_client
    from server.identity.app import answer_defaults
    from server.knowledge.app import item_links_write
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    v.open_gates(monkeypatch)
    tag = uuid.uuid4().hex[:6]
    org, first, second = unique_org("dscopes"), f"col-eng-{tag}", f"ops-{tag}"
    # A decision of the second is compared with the first's only when every reader of the
    # second also reads the first.
    await granted_to_everyone(org, first)

    async def opened() -> bool:
        return True

    async def stored(org: str, namespace: str) -> list[str]:
        return [first, second] if namespace in (first, second) else []

    async def stored_sets(org: str, namespaces: list[str]) -> dict[str, list[str]]:
        return {ns: await stored(org, ns) for ns in namespaces}

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(answer_defaults, "stored", stored)
    monkeypatch.setattr(answer_defaults, "stored_sets", stored_sets)
    return org, first, second


def _days_ago(n: int) -> datetime:
    return utc_now().replace(microsecond=0) - timedelta(days=n)


async def test_a_decision_stated_in_two_scopes_is_two_decisions_joined_by_restates(
    scopes: tuple[str, str, str],
) -> None:
    """Fails when a statement in another scope adds an edge or a version to the decision
    there instead of being its own decision, when no `restates` link joins the two, when
    the earlier-said decision owns it, or when a reader of one scope resolves the other's
    decision."""
    from server.memory.app import decision_ends

    org, first, second = scopes
    key = v.key()
    report = await v.mine(org, first, "notes/standup.md", v.doc(v.THREE), at=_days_ago(3))
    assert v.action(report, key) == "written", report.records
    report = await v.mine(org, second, "notes/review.md", v.doc(v.THREE), at=_days_ago(1))
    assert v.action(report, key) == "written", report.records

    assert list(await v.edges_of(org, first, key)) == ["notes/standup.md"]
    assert list(await v.edges_of(org, second, key)) == ["notes/review.md"]
    assert len(await v.records_of(org, first, key)) == 1
    earlier, later = decision_address(first, key), decision_address(second, key)
    assert await v.links_of(org, second, key) == {
        "decided_in": [(canonical("notes/review.md"), later)],
        "restates": [(later, earlier)],
    }
    assert await v.links_of(org, first, key) == {
        "decided_in": [(canonical("notes/standup.md"), earlier)]
    }

    alone = await decision_ends.resolve(org, [first], [earlier, later])
    assert alone == {earlier: decision_ends.DecisionEnd(first, v.THREE, "derived"), later: None}
    both = await decision_ends.resolve(org, [first, second], [earlier, later])
    assert both[later] == decision_ends.DecisionEnd(second, v.THREE, "derived")
    assert list(await lineage.rows(org, first)) == [key]
    assert list(await lineage.rows(org, second)) == [key]


async def _cascade(org: str, namespace: str) -> Counter[str]:
    """One cascade sweep of the namespace, as the lineage worker runs it, once ClickHouse
    holds every revision the authority committed."""
    from server.memory.app import decision_cascade

    await lineage.projected(org, namespace)
    counts: Counter[str] = Counter()
    await decision_cascade.cascade_namespace(org, namespace, [namespace], counts)
    return counts


async def test_a_decision_retired_and_revived_keeps_its_restates_link(
    scopes: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the retire of the decision that owns a `restates` link tombstones the
    link, or the revive's set leaves it out: the link lives only as its row, so a set
    that dropped it would lose it for good, and no mining compares the decision again."""
    from server.settings import settings

    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    org, first, second = scopes
    key, uri = v.key(), "notes/review.md"
    await v.mine(org, first, "notes/standup.md", v.doc(v.THREE), at=_days_ago(3))
    await v.mine(org, second, uri, v.doc(v.THREE), at=_days_ago(1))
    earlier, later = decision_address(first, key), decision_address(second, key)
    decided = {"decided_in": [(canonical(uri), later)]}
    restates = {"restates": [(later, earlier)]}
    assert await v.links_of(org, second, key) == decided | restates

    await lineage.older_build_write(org, second, uri, deleted=True)
    assert (await _cascade(org, second))["retired"] == 1
    assert await v.links_of(org, second, key) == restates

    await lineage.older_build_write(org, second, uri, deleted=False)
    assert (await _cascade(org, second))["restored"] == 1
    assert (await v.links_of(org, second, key))["restates"] == restates["restates"]
