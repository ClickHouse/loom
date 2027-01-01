"""A user's erasure that runs while a link target check pass writes a page, against a
ClickHouse server in this process: the pass's insert waits for the whole saga, then
writes the check rows of links the saga has just deleted. Its erasure fence finds those
links gone and deletes the rows, so the user's census counts none once the pass ends,
another writer's row stays, and the pass's next run writes no row for the erased links.
The erasure of a label namespace takes the documents that carry its removal with the check
rows of their links, and keeps a document's rows that only record it among their target
holders'.

A defect these fail on: a fence that misses an erasure that ended during the page, a
fence read that answers a deleted link as present, or a delete that leaves a version of
a check row. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Sequence
from typing import Any

import pytest

from server.auth import machines
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import ledger_reads, saga_steps
from server.erasure.app.saga import begin_erasure, run_saga
from server.erasure.store import census
from server.knowledge.app import item_links_write, link_checks
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    DerivationCounts,
    ItemRef,
    LinkAssertion,
    Writer,
    field_asserter,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import item_links as links_store
from server.knowledge.store import link_checks as checks_store
from server.knowledge.store import sources as sources_store
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS, SOURCE = "eng", "tracker"
OWNER = "https://tickets.example.com/acme/1"
KEPT = "https://wiki.example.com/acme/plan"


def _insert(ch_client: Any, table: str, rows: Sequence[dict[str, Any]]) -> None:
    ch_client.insert(table, [list(r.values()) for r in rows], column_names=list(rows[0]))


def _seed(ch_client: Any, org: str, user: str, version: int) -> None:
    """The source's item, with two links the user wrote and one another writer did."""
    seed_source(ch_client, org, NS, SOURCE)
    item = ItemRef(org, NS, OWNER, 1, SOURCE)
    sync = Writer(actor="process:sync", source_class="imported", user_id="sync@example.com")
    _insert(
        ch_client,
        "loom.item_derivations",
        [
            links_store.derivation_row(
                item,
                sync,
                content_sha256="ab" * 32,
                profile_version=1,
                profile_digest="d",
                state="current",
                counts=DerivationCounts(links_written=3),
                version=version,
            )
        ],
    )
    theirs = Writer(actor=f"human:{user}", source_class="imported", user_id=user)

    def link(to: str, writer: Writer, asserter: str) -> dict[str, Any]:
        a = LinkAssertion("references", OWNER, to, Basis.STATED, Authority.LEAD, asserter)
        return links_store.link_row(item, a, writer, asserted_at=_now(), version=version)

    _insert(
        ch_client,
        "loom.item_links",
        [
            link("issue://example/app/7", theirs, field_asserter("refs")),
            link("issue://example/app/8", theirs, field_asserter("refs")),
            link(KEPT, sync, field_asserter("see_also")),
        ],
    )


def _now() -> Any:
    from server.core.datetimes import naive_utc_now_ms

    return naive_utc_now_ms()


async def _erase(org: str, user: str) -> None:
    request, row, erasure_id, now = await begin_erasure(
        ErasureRequestInput(org=org, scope_type="user_id", scope_value=user, requester="it")
    )
    out = await run_saga(
        input=request, row=row, erasure_id=erasure_id, requested_at=now, previously_completed=set()
    )
    assert out.status == "completed", out.residue


def _checks(ch_client: Any, org: str) -> dict[str, str]:
    """target -> user of every check row of the org, every version."""
    rows = ch_client.query(
        "SELECT to_address, user_id FROM loom.link_target_checks WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    return {r[0]: r[1] for r in rows}


async def test_a_user_erasure_during_a_page_leaves_no_check_row_of_its_links(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, user = unique_org("linkfence"), f"dana-{uuid.uuid4().hex[:6]}@example.com"

    async def opened(*_: Any) -> bool:
        return True

    every = sources_store.all_active_sources

    async def ours(**kw: Any) -> list[KnowledgeSource]:
        return [s for s in await every(**kw) if s.org == org]

    monkeypatch.setattr(machines, "fleet_at", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(sources_store, "all_active_sources", ours)
    insert = checks_store.insert
    erased: list[bool] = []

    async def erase_first(rows: Sequence[dict[str, Any]], **kw: Any) -> None:
        if not erased:  # the saga runs to its end after the page's read, before its insert
            erased.append(True)
            await _erase(org, user)
        await insert(rows, **kw)

    monkeypatch.setattr(checks_store, "insert", erase_first)
    _seed(ch_client, org, user, time.time_ns() - 3600 * 10**9)
    async with stores():
        first = await link_checks.run_pass()
        spellings = await saga_steps.folded_spellings(org, user)
        left = await census.residue_census(
            org, "user_id", user, contact_keys=[], spellings=spellings
        )
        after_first = _checks(ch_client, org)
        # The next pass waits out the erasure's ledger margin, then reads the page again.
        monkeypatch.setattr(ledger_reads, "LEDGER_CLOCK_MARGIN_S", 0)
        await asyncio.sleep(1.1)
        await link_checks.run_pass()
        after_next = _checks(ch_client, org)

    assert erased and first["namespaces"] == 1
    assert left.get("loom.link_target_checks", 0) == 0, left
    # the fence kept the row of the link the erasure left
    assert after_first == {KEPT: "sync@example.com"}
    assert after_next == {KEPT: "sync@example.com"}


async def test_the_erasure_of_a_label_namespace_deletes_the_checks_of_a_document_it_takes(
    ch_client: Any,
) -> None:
    from server.erasure.app import label_reach
    from server.knowledge.domain.addresses import key
    from server.knowledge.domain.link_checks import LinkEnd, check_row
    from server.memory.app.labels import Reached
    from tests.integration import _mirrored_copy

    org = unique_org("linkreach")
    entry = f"x-{uuid.uuid4().hex[:6]}#0:default_label"

    def row(owner: str, to: str, **carried: list[str]) -> dict[str, Any]:
        end = LinkEnd(
            org=org,
            namespace=NS,
            owner_uri=owner,
            asserter=field_asserter("refs"),
            relation="references",
            to_key=key(org, to),
            from_key=key(org, owner),
            to_address=to,
            link_version=time.time_ns(),
            removed=False,
            agent="-",
            user_id="sync@example.com",
            session_id="-",
            actor="process:sync",
            source_class="imported",
        )
        at = _now()
        return (
            check_row(
                end, source_name=SOURCE, state="resolved", holders=[NS], mirrored=False, at=at
            )
            | carried
        )

    _insert(
        ch_client,
        "loom.link_target_checks",
        [
            row(OWNER, "issue://example/app/1", reach_removed=[entry]),
            row(KEPT, "issue://example/app/2", holder_removed=[entry]),
            row(KEPT, "issue://example/app/3"),
        ],
    )
    async with stores():
        await _mirrored_copy.document(
            org, NS, OWNER, "the ticket", title="t", reach_removed=(entry,)
        )
        await _mirrored_copy.document(org, NS, KEPT, "the plan", title="p")
        reach = Reached((), (entry,))
        rows = await label_reach._erase_rows(org, NS, reach, None, taken_rows=0)
        taken, held = await label_reach._erase_documents_of(
            org, uuid.uuid4().hex, NS, reach, None, ""
        )
    assert (rows + taken, held) == (1, {})
    assert set(_checks(ch_client, org)) == {"issue://example/app/2", "issue://example/app/3"}
