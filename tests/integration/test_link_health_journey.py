"""An operator reads a source's link health on four surfaces in turn, in this process on
the suite's ClickHouse, each op's answer read back from its wire JSON by the op's output
model (`server.operations.registry`):

1. Container freshness. tracker_b of the linked corpus (`tests/fixtures/linked_corpus.py`)
   records three channels over two turns, the second with one channel failing. A reader
   of `eng` lists the source with that channel first, still at the first turn's time, and
   named as its lagging container, and an org admin's org-wide list names it on the
   source's row.
2. Derived-table health. Tombstone links of the org are written into `loom.item_links`
   until its tombstone share passes `knowledge_derived_deleted_share_alert`, at most
   MAX_TOMBSTONES of them, and the deleted-share pass runs. The workers status read
   (`/v1/admin/workers.status`) shows the pass's row with the share the table holds, over
   the threshold and counted so.
3. Unresolved references. A namespace admin lists `eng` with `unresolved`: tracker_b's five
   links to the missing issue are one unresolved group with its sample, and its thirty
   legacy tickets are counted apart. `loom knowledge source list --unresolved --json`,
   whose request the same op answers in this process, prints the same report.
4. Extractor precision. A shipped rule's links, labelled incorrect until the audit decides,
   read below the precision floor, and the audit's status says they serve as leads.

The last block holds the four answers together. A defect these fail on: a lagging
container missing from either list, a share the pass reads otherwise than the table holds or
leaves off its status row, a CLI report that differs from the list's, an extractor below
the floor that still serves strong. Each surface's other cases are its own tests'. Skips
without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.cli import app as cli
from server.cli import knowledge_source as source_cli
from server.insights.app import admin_routes
from server.knowledge.app import link_checks
from server.knowledge.domain import source_containers
from server.knowledge.domain.source_containers import Seen
from server.knowledge.domain.source_contract import content_bound_s
from server.knowledge.store import sources as sources_store
from server.knowledge.workers import derived_share
from server.observability import invocation
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.fixtures import linked_corpus as corpus
from tests.integration._in_process import stores
from tests.integration._resources import unique_org
from tests.integration.test_link_audits import (
    ISSUE_LINK,
    ISSUES,
    NAME,
    SHIPPED,
    URL_REFS,
    _label_next,
    _many,
    _source,
)
from tests.integration.test_link_audits import gate_open as gate_open  # the fixture
from tests.integration.test_link_target_checks import _declare, _scoped
from tests.integration.test_link_target_checks import open_fleet as open_fleet  # the fixture

pytestmark = pytest.mark.usefixtures("ch_target_required")

AN_HOUR_AGO_NS = 3600 * 10**9
# tracker_b's channels by id; FAILING fails on the second turn.
CHANNELS = {"C0DEPLOYS": "deploys", "C0BUILDS": "builds", "C0RELEASES": "releases"}
FAILING = "C0DEPLOYS"
# The namespace of the org's tombstone links, which no other read of the test touches.
RETIRED_NS = "archive"
# How far over the threshold the tombstones put item_links' share, so the rows other
# writers add meanwhile keep it over.
MARGIN = 0.05
# The most tombstone links the share step writes: the suite's own writes leave item_links
# far smaller than a table that needs more to pass the threshold.
MAX_TOMBSTONES = 100_000


def _admin(org: str) -> AuthInfo:
    """A person who administers `eng`."""
    return AuthInfo(
        subject="ada@example.com",
        org=org,
        namespaces=(corpus.ENG,),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )


def _org_admin(org: str) -> AuthInfo:
    """A person who administers the org, as the org-wide source list requires."""
    return AuthInfo(
        subject="olu@example.com",
        org=org,
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )


async def _call(op: str, caller: AuthInfo, **body: Any) -> Any:
    """`op` answered to `caller` in this process, read back from its wire JSON by the op's
    output model."""
    declared = OPERATIONS_BY_NAME[op]
    token = current_auth_var.set(caller)
    try:
        answer = await declared.handler(declared.input_model.model_validate(body))
    finally:
        current_auth_var.reset(token)
    return declared.output_model.model_validate(answer.model_dump(mode="json"))


async def _two_turns(org: str, now: datetime) -> str:
    """tracker_b's sync state after two turns, its channels recorded as a turn records them:
    every channel read up to two freshness bounds before `now`, then FAILING failing while
    the others read up to `now`. The first turn's time, as stored."""
    bound = content_bound_s(
        settings.knowledge_source_sync_interval_seconds,
        settings.knowledge_source_age_objective_factor,
    )
    then = (now - timedelta(seconds=2 * bound)).isoformat()

    def read_up_to(at: str) -> dict[str, Seen]:
        return {
            cid: Seen(name=name, health="ok", synced_through=at, error="")
            for cid, name in CHANNELS.items()
        }

    first, _ = source_containers.merge({}, read_up_to(then), CHANNELS, now=then)
    failed = Seen(name=CHANNELS[FAILING], health="failing", synced_through=None, error="http_503")
    second = read_up_to(now.isoformat()) | {FAILING: failed}
    containers, _ = source_containers.merge(first, second, CHANNELS, now=now.isoformat())
    src = await sources_store.get_source(org, corpus.ENG, corpus.TRACKER_B)
    assert src is not None
    await sources_store.write_state(
        org,
        corpus.ENG,
        corpus.TRACKER_B,
        source_id=src.source_id,
        state_value="",
        detail={
            "status": "ok",
            "last_synced_at": now.isoformat(),
            source_containers.CONTAINERS: containers,
        },
    )
    return then


def _item_links_counts(ch_client: Any) -> tuple[int, int]:
    """(rows, tombstone rows) of `loom.item_links`, counted as the pass counts them."""
    rows, deleted = ch_client.query(
        "SELECT count(), countIf(removed != 0) FROM loom.item_links"
    ).result_rows[0]
    return int(rows), int(deleted)


def _tombstones_over(ch_client: Any, org: str, share: float) -> None:
    """Tombstone links of `org` in RETIRED_NS, as many as put the tombstone share of
    `loom.item_links` over `share` at this read, at least 100 and at most MAX_TOMBSTONES:
    the suite's ClickHouse is shared, so the rows the table already holds decide how many."""
    rows, deleted = _item_links_counts(ch_client)
    n = max(100, math.floor((share * rows - deleted) / (1 - share)) + 1)
    assert n <= MAX_TOMBSTONES, f"item_links holds {rows} rows: {n} tombstones to pass {share}"
    ch_client.command(
        "INSERT INTO loom.item_links (org, namespace, owner_uri, asserter, relation, "
        "to_address, to_key, basis, authority, actor, source_class, removed) "
        "SELECT {org:String}, {ns:String}, concat('https://tickets.example.com/retired/', "
        "toString(number)), 'stated:text', 'references', 'issue://example/app/0', 1, "
        "'stated', 'lead', 'test', 'imported', 1 FROM numbers({n:UInt64})",
        parameters={"org": org, "ns": RETIRED_NS, "n": n},
    )


def _drop_tombstones(ch_client: Any, org: str) -> None:
    # item_link_ends_mv copied each link's ends; the copy goes first, as erasure orders it.
    for table in ("item_link_ends", "item_links"):
        ch_client.command(
            f"DELETE FROM loom.{table} WHERE org = {{org:String}} AND namespace = {{ns:String}}",
            parameters={"org": org, "ns": RETIRED_NS},
        )


async def _printed(
    org: str, admin: AuthInfo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    """What `loom knowledge source list --unresolved --json` prints for `admin`, its
    request answered by the op in this process. The command runs in a thread, and its
    call waits on this loop."""
    loop = asyncio.get_running_loop()
    sent: list[dict[str, Any]] = []

    def post_op(url: str, op: str, body: dict[str, Any], token: str) -> tuple[int, Any]:
        sent.append({"op": op, **body})
        answer = asyncio.run_coroutine_threadsafe(_call(op, admin, **body), loop).result()
        return 200, answer.model_dump(mode="json")

    monkeypatch.setattr(source_cli, "connect", lambda args: ("t", "--token"))
    monkeypatch.setattr(source_cli, "refused_for_agent", lambda source: False)
    monkeypatch.setattr(source_cli, "post_op", post_op)
    argv = ["knowledge", "source", "list", "--namespace", corpus.ENG, "--org", org]
    capsys.readouterr()
    assert await asyncio.to_thread(cli.main, [*argv, "--unresolved", "--json"]) == 0
    assert sent == [
        {"op": "knowledge.source.list", "org": org, "namespace": corpus.ENG, "unresolved": True}
    ]
    return json.loads(capsys.readouterr().out)


async def test_an_operator_sees_container_freshness_the_derived_deleted_share_unresolved_references_and_extractor_precision(
    ch_client: Any,
    open_fleet: None,
    gate_open: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    org = unique_org("link-health")
    _scoped(monkeypatch, org)
    # The fewest labels an audit decides on.
    monkeypatch.setattr(settings, "knowledge_extractor_audit_min_labels", 20)
    admin = _admin(org)
    try:
        async with stores():
            await corpus.seed(org, ch_client, version=time.time_ns() - AN_HOUR_AGO_NS)
            await _declare(org, ["legacy"])
            src = await _source(ch_client, org, corpus.ENG, SHIPPED)
            await _many(src, ISSUES, ISSUE_LINK)
            await _label_next(org, 20, "incorrect", extractor=URL_REFS)
            await link_checks.run_pass()
            then = await _two_turns(org, datetime.now(UTC).replace(microsecond=0))

            # Container freshness, as a reader of the namespace lists its sources.
            listed = await _call(
                "knowledge.source.list", corpus.reader(org), org=org, namespace=corpus.ENG
            )
            (tracker,) = [e for e in listed.sources if e.name == corpus.TRACKER_B]
            sync = tracker.sync
            assert sync.containers_total == len(CHANNELS)
            first = sync.containers[0]
            assert (first.id, first.health, first.error) == (FAILING, "failing", "http_503")
            assert first.synced_through == then == min(c.synced_through for c in sync.containers)
            assert sync.lagging_container == CHANNELS[FAILING]
            # The same source's row on the org-wide list, as an org admin reads every source.
            org_page = await _call("knowledge.source.list_org", _org_admin(org), org=org)
            (org_row,) = [
                r
                for r in org_page.sources
                if (r.namespace, r.name) == (corpus.ENG, corpus.TRACKER_B)
            ]
            assert org_row.lagging_container == CHANNELS[FAILING]

            # Derived-table health, as the workers status read serves the pass's row.
            threshold = settings.knowledge_derived_deleted_share_alert
            _tombstones_over(ch_client, org, threshold + MARGIN)
            before = _item_links_counts(ch_client)
            outcome = await derived_share.run_pass()
            after = _item_links_counts(ch_client)
            status = await admin_routes.admin_workers_status()
            shown = status.workers["knowledge_derived_share"]["last_outcome"]
            assert shown == outcome and shown["failed"] == 0
            # Exact while nothing else wrote the table between the two reads.
            read = sorted(round(deleted / rows, 4) for rows, deleted in (before, after))
            assert read[0] <= shown["item_links_share"] <= read[1]
            assert shown["item_links_share"] > threshold and shown["over_threshold"] >= 1

            # Unresolved references, as a namespace admin lists them, then prints them.
            report = await _call(
                "knowledge.source.list", admin, org=org, namespace=corpus.ENG, unresolved=True
            )
            assert report.applied == []
            (b,) = [e.unresolved for e in report.sources if e.name == corpus.TRACKER_B]
            assert b is not None
            assert (b.links, b.unresolved, b.unresolvable, b.complete) == (35, 5, 30, True)
            groups = {(g.relation, g.container): g for g in b.groups}
            missing = groups[("references", "issue://example/app")]
            assert (missing.unresolved, missing.samples) == (5, [corpus.MISSING])
            assert groups[("references", "legacy://tickets")].unresolvable == 30
            printed = await _printed(org, admin, monkeypatch, capsys)
            (as_printed,) = [
                s["unresolved"] for s in printed["sources"] if s["name"] == corpus.TRACKER_B
            ]
            assert as_printed == b.model_dump(mode="json")

            # Extractor precision, as the audit's status answers a namespace admin.
            with invocation.bind({"transport": "http"}):
                audit = await _call(
                    "knowledge.links.audit",
                    admin,
                    org=org,
                    namespace=corpus.ENG,
                    source=NAME,
                    extractor=URL_REFS,
                )
            assert (audit.origin, audit.labels, audit.incorrect) == ("default", 20, 20)
            assert audit.lower_bound is not None and audit.lower_bound < audit.floor
    finally:
        _drop_tombstones(ch_client, org)

    # The four answers together: the channel behind on both lists, the deleted share past
    # its threshold, the unresolved and declared links, and the extractor serving as leads.
    assert {
        "lagging_container": (sync.lagging_container, org_row.lagging_container),
        "item_links_over_threshold": shown["item_links_share"] > threshold,
        "unresolved": (b.unresolved, b.unresolvable),
        "extractor": (audit.verdict, audit.serving),
    } == {
        "lagging_container": (CHANNELS[FAILING], CHANNELS[FAILING]),
        "item_links_over_threshold": True,
        "unresolved": (5, 30),
        "extractor": ("below_floor", "lead"),
    }
