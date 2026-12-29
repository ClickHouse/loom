"""The unresolved-reference report of `knowledge.source.list` over the linked corpus
(`tests/fixtures/linked_corpus.py`): the link target check pass runs in this process, and
the test server answers the list over HTTP. The namespace admin of `eng` sees tracker_b's
five links to the missing issue as one unresolved group with one sample, its thirty legacy
tickets counted apart, and `complete` once the pass walked the namespace; before the first
pass, in an org of its own since the server keeps a report a minute, each source answers
zeros and `complete: false`. A writer of `eng` gets no report, with the field named in
`applied`. tracker_a's link to the `ops` runbook resolves for an
admin who reads `ops` and is unresolved for one who does not, and its link to a copy only a
mirror holds is unresolved for both; no answer names a holder namespace or the held
document's title. A link whose row carries a removal that lapsed gives a check row that
carries it: an admin who does not read the removed namespace gets no count and no sample
of it, and one who reads it gets both. A target held only by a document that carries the
removal is unresolved for the first admin and resolved for the second, and a target a plain
document holds is resolved for both.

A defect these fail on: a statement the server refuses, a report read without FINAL or
outside the admin's reach, a holder namespace or title in the answer, a report for a
caller who is no namespace admin, or `complete` read from anything but the worker's walk.
The cases over a fake store are the unit tests' (`tests/unit/test_unresolved_report.py`).
Skips without LOOM_BASE_URL or LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import pytest

from server.knowledge.api.models_sources import KnowledgeSourceListOutput
from server.knowledge.app import link_checks
from tests.fixtures import linked_corpus as corpus
from tests.integration import _mirrored_copy
from tests.integration._in_process import stores
from tests.integration._older_notes import lapsed_removal
from tests.integration._payloads import _post
from tests.integration._resources import unique_org
from tests.integration.test_label_lapse_reads import _ADOPTED_S as _REMOVALS_ADOPTED_S
from tests.integration.test_link_target_checks import _declare, _scoped
from tests.integration.test_link_target_checks import open_fleet as open_fleet  # the fixture

pytestmark = pytest.mark.usefixtures("ch_target_required")

AN_HOUR_AGO_NS = 3600 * 10**9


def listed(base: str, token: str, org: str) -> tuple[KnowledgeSourceListOutput, str]:
    """`knowledge.source.list` of `eng` with `unresolved`, parsed by its output model, and
    its raw body."""
    body = {"org": org, "namespace": corpus.ENG, "unresolved": True}
    r = _post(base, token, "knowledge.source.list", body)
    assert r.status_code == 200, r.text[:400]
    return KnowledgeSourceListOutput.model_validate(r.json()), r.text


def reports(out: KnowledgeSourceListOutput) -> dict[str, Any]:
    """source name -> its report as the wire carries it."""
    return {
        e.name: e.unresolved.model_dump(mode="json") if e.unresolved else None for e in out.sources
    }


def groups(report: dict[str, Any]) -> dict[tuple[str, str], tuple[int, int, int, list[str]]]:
    """(relation, container) -> (links, unresolved, unresolvable, samples) of each group."""
    return {
        (g["relation"], g["container"]): (
            g["links"],
            g["unresolved"],
            g["unresolvable"],
            g["samples"],
        )
        for g in report["groups"]
    }


async def test_before_the_first_pass_each_source_reports_no_link_and_is_not_complete(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, open_fleet: None
) -> None:
    org = unique_org("unresolved-early")
    admin = mint_test_token(org=org, namespaces=[corpus.ENG], roles=["admin"], subject="ada")
    async with stores():
        await corpus.seed(org, ch_client, version=time.time_ns() - AN_HOUR_AGO_NS)
    out, _ = listed(control_plane_url, admin, org)
    shown = reports(out)
    # The mirrored source is listed to its admin too, with no report of its links.
    assert shown.pop("restricted") is None
    assert set(shown) == {corpus.TRACKER_A, corpus.TRACKER_B}
    for report in shown.values():
        assert report == {
            "links": 0,
            "unresolved": 0,
            "unresolvable": 0,
            "groups": [],
            "truncated": False,
            "checked_at": None,
            "complete": False,
        }


async def test_an_admin_reads_each_sources_unresolved_links_within_their_reach(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    open_fleet: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, org = control_plane_url, unique_org("unresolved")
    _scoped(monkeypatch, org)
    admin = mint_test_token(org=org, namespaces=[corpus.ENG], roles=["admin"], subject="ada")
    insider = mint_test_token(
        org=org, namespaces=[corpus.ENG, corpus.OPS], roles=["admin"], subject="ivy"
    )
    writer = mint_test_token(org=org, namespaces=[corpus.ENG], roles=["writer"], subject="wes")
    async with stores():
        c = await corpus.seed(org, ch_client, version=time.time_ns() - AN_HOUR_AGO_NS)
        await _declare(org, ["legacy"])
        await link_checks.run_pass()

    # a missing issue counts once per link and gives one sample; the legacy tickets count apart
    out, raw = listed(base, admin, org)
    assert out.applied == []
    b = reports(out)[corpus.TRACKER_B]
    assert (b["links"], b["unresolved"], b["unresolvable"], b["complete"]) == (35, 5, 30, True)
    assert groups(b) == {
        ("references", "issue://example/app"): (5, 5, 0, [corpus.MISSING]),
        ("references", "legacy://tickets"): (30, 0, 30, []),
    }
    assert b["checked_at"] is not None and not b["truncated"]

    # a target only ops or a mirror holds is unresolved for an admin who reads eng alone
    a = reports(out)[corpus.TRACKER_A]
    shown = groups(a)
    assert shown[("fixed_by", "change://example/app")] == (3, 0, 0, [])
    assert shown[("backport", "change://example/app")] == (2, 0, 0, [])
    assert shown[("references", "https://wiki.example.com/ops")] == (1, 1, 0, [corpus.OPS_TARGET])
    assert shown[("references", "entity:service")] == (1, 1, 0, [corpus.ENTITY_TARGET])
    (mirrored,) = [g for g in a["groups"] if c.mirror_target in g["samples"]]
    assert (mirrored["links"], mirrored["unresolved"]) == (1, 1)
    assert (a["links"], a["unresolved"], a["unresolvable"]) == (8, 3, 0)
    # nothing of the holding documents: no title, no holder or mirror namespace
    report_text = json.dumps([e.get("unresolved") for e in json.loads(raw)["sources"]])
    assert "Runbook" not in report_text and f'"{corpus.OPS}"' not in report_text
    assert c.mirror not in report_text

    inside, _ = listed(base, insider, org)
    known = reports(inside)[corpus.TRACKER_A]
    assert groups(known)[("references", "https://wiki.example.com/ops")] == (1, 0, 0, [])
    assert groups(known)[("references", "entity:service")] == (1, 0, 0, [])
    assert known["unresolved"] == 1  # the copy only a mirror holds
    # the check time is the namespace's last recheck lap, the same whatever the reach
    assert known["checked_at"] == a["checked_at"] == b["checked_at"]

    plain, plain_raw = listed(base, writer, org)
    assert [(n.field, n.requested, n.served, n.reason) for n in plain.applied] == [
        ("unresolved", True, False, "admin_only")
    ]
    assert all("unresolved" not in e for e in json.loads(plain_raw)["sources"])


async def test_a_lapsed_removal_hides_links_from_an_admin_without_it(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    open_fleet: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base, org = control_plane_url, unique_org("unresolved-lapsed")
    removed = f"x-{uuid.uuid4().hex[:6]}"
    # a missing target linked by a row that carries the removal; a target only a document
    # that carries it holds; a target a plain document holds
    hidden, held, plain = "issue://example/app/404", "issue://example/app/405", corpus.ISSUES[1]
    _scoped(monkeypatch, org)
    admin = mint_test_token(org=org, namespaces=[corpus.ENG], roles=["admin"], subject="ada")
    holder = mint_test_token(
        org=org, namespaces=[corpus.ENG, removed], roles=["admin"], subject="ivy"
    )
    async with stores():
        c = await corpus.seed(org, ch_client, version=time.time_ns() - AN_HOUR_AGO_NS)
        await _declare(org, ["legacy"])
        entry = lapsed_removal(ch_client, org, corpus.ENG, removed)
        removed_at = time.monotonic()
        await _mirrored_copy.document(
            org, corpus.ENG, held, "The derived item.", title=held, reach_removed=(entry,)
        )
        carried, *links = (
            corpus.link(
                org, corpus.TRACKER_B_ITEMS[0], to, source=corpus.TRACKER_B, version=c.version
            )
            for to in (hidden, held, plain)
        )
        corpus.insert(ch_client, "loom.item_links", [carried | {"reach_removed": [entry]}, *links])
        await link_checks.run_pass()
    rows = ch_client.query(
        "SELECT to_address, state, label_set_id, reach_removed, holder_removed "
        "FROM loom.link_target_checks FINAL WHERE org = {org:String} "
        "AND to_address IN {to:Array(String)} ORDER BY to_address",
        parameters={"org": org, "to": [hidden, held, plain]},
    ).result_rows
    # the link's own removals in `reach_removed`, its target holders' in `holder_removed`
    assert rows == [
        (plain, "resolved", 0, [], []),
        (hidden, "unresolved", 0, [entry], []),
        (held, "resolved", 0, [], [entry]),
    ]
    # a list may reach any process, and each holds the org's removals for one cache life
    await asyncio.sleep(max(0.0, removed_at + _REMOVALS_ADOPTED_S - time.monotonic()))

    out, raw = listed(base, admin, org)
    b = reports(out)[corpus.TRACKER_B]
    assert (b["links"], b["unresolved"], b["unresolvable"]) == (37, 6, 30)
    assert groups(b)[("references", "issue://example/app")] == (7, 6, 0, [held, corpus.MISSING])
    assert hidden not in raw and removed not in raw

    inside, _ = listed(base, holder, org)
    known = reports(inside)[corpus.TRACKER_B]
    assert (known["links"], known["unresolved"], known["unresolvable"]) == (38, 6, 30)
    assert groups(known)[("references", "issue://example/app")] == (
        8,
        6,
        0,
        [hidden, corpus.MISSING],
    )
