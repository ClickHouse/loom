"""Exact document reads distinguish discovery errors from conditional admission failures."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.knowledge.app.source_access import Admitted
from server.observability import degradations

MIRROR = "acl-" + "1" * 24


@pytest.fixture
def world(monkeypatch):
    from server.knowledge.app import source_documents as app

    phases = []
    source = "11111111-1111-4111-8111-111111111111"
    row = SimpleNamespace(
        org="acme",
        namespace=MIRROR,
        source_uri="gdrive:file#native#" + source,
        version=10,
        revision=0,
    )
    plan = SimpleNamespace(
        org="acme",
        discovery_sources={(MIRROR, source): "team"},
        failed=False,
        unread=False,
        current=lambda _item: True,
    )

    async def discover(org, pairs):
        phases.append(("discover", org, pairs))
        return [{"namespace": ns, "source_uri": uri} for ns, uri in pairs]

    async def check(candidates, *, chunks=False):
        phases.append("check")
        assert not chunks
        return [
            Admitted(
                "team",
                c,
                {"version": 10, "revision": 0, "ingested_at": datetime(2025, 1, 1, tzinfo=UTC)},
            )
            for c in candidates
        ]

    async def contents(*args):
        phases.append(("contents", args))
        return row

    plan.check = AsyncMock(side_effect=check)
    monkeypatch.setattr(app.pg, "enabled", lambda: False)
    monkeypatch.setattr(app.evidence, "metadata", AsyncMock(side_effect=discover))
    monkeypatch.setattr(app.store, "contents", AsyncMock(side_effect=contents))
    return app, plan, row, phases


async def test_document_text_is_read_only_at_admitted_metadata_identity(world):
    app, plan, row, phases = world
    result = await app.get(plan, "team", "gdrive:file#native")
    assert result.row is row and result.admitted.namespace == "team"
    assert phases == [
        ("discover", "acme", [(MIRROR, row.source_uri)]),
        "check",
        ("contents", ("acme", MIRROR, row.source_uri, 10, 0)),
        "check",
    ]


async def test_each_read_tags_its_own_statements_and_leaves_the_callers_tag(world):
    """Fails when a get or an admission of a mirrored copy leaves the tag it sets for its
    own statements on the caller's later statements: a per-item check runs only where the
    mirror holds something to check, so the caller's statements would carry another tag
    where a list refused a decision; or when a content read carries the discovery's tag."""
    from server.core.ch import current_query_tag, query_tag

    app, plan, row, _phases = world
    tags = []
    discover = app.evidence.metadata.side_effect
    contents = app.store.contents.side_effect

    async def metadata(*args):
        tags.append(("discover", current_query_tag()))
        return await discover(*args)

    async def content(*args):
        tags.append(("contents", current_query_tag()))
        return await contents(*args)

    app.evidence.metadata.side_effect = metadata
    app.store.contents.side_effect = content
    with query_tag("decision.precedents r1"):
        assert await app.get(plan, "team", "gdrive:file#native") is not None
        assert current_query_tag() == "decision.precedents r1"
        found = await app.admitted_copies(plan, "team", [(MIRROR, row.source_uri)])
        assert len(found) == 1
        assert current_query_tag() == "decision.precedents r1"
    assert tags == [
        ("discover", "knowledge.mirror.document_discovery"),
        ("contents", "knowledge.mirror.document"),
        ("discover", "knowledge.mirror.document_discovery"),
    ]


async def test_an_admission_reads_every_copy_in_one_discovery_and_one_check(world):
    """Fails when an admission of many copies reads them in rounds: each round's check reads
    the plan's scope again, so a count over 1,000 per-item decisions sent some 80
    statements where one discovery read and one check answer it."""
    app, plan, _row, phases = world
    ((_mirror, source),) = plan.discovery_sources
    copies = [(MIRROR, f"gdrive:file-{i:03d}#native#{source}") for i in range(200)]
    assert len(await app.admitted_copies(plan, "team", copies)) == 200
    assert phases == [("discover", "acme", sorted(copies)), "check"]
    assert len(plan.check.await_args.args[0]) == 200


@pytest.mark.parametrize("state", ["failed", "unread", "other_namespace"])
async def test_failed_plan_keeps_selected_discovery_but_never_reads_content(world, state):
    app, plan, _row, phases = world
    if state == "other_namespace":
        plan.discovery_sources = {key: "other" for key in plan.discovery_sources}
    else:
        setattr(plan, state, True)
    assert await app.get(plan, "team", "gdrive:file#native") is None
    assert phases == (
        [] if state == "other_namespace" else [("discover", "acme", [(MIRROR, _row.source_uri)])]
    )
    plan.check.assert_not_awaited()
    app.store.contents.assert_not_awaited()


async def test_missing_or_denied_document_never_reads_text(world):
    app, plan, _row, _phases = world
    app.evidence.metadata.return_value = []
    app.evidence.metadata.side_effect = None
    assert await app.get(plan, "team", "gdrive:file#native") is None
    app.store.contents.assert_not_awaited()
    app.evidence.metadata.side_effect = lambda _org, pairs: [
        {"namespace": ns, "source_uri": uri} for ns, uri in pairs
    ]
    plan.check.side_effect = None
    plan.check.return_value = []
    assert await app.get(plan, "team", "gdrive:file#native") is None
    app.store.contents.assert_not_awaited()


@pytest.mark.parametrize(
    "field,value",
    [
        ("org", "other"),
        ("namespace", "other"),
        ("source_uri", "other"),
        ("version", 11),
        ("revision", 1),
    ],
)
async def test_unexpected_content_invalidates_every_mirror(world, field, value):
    app, plan, row, _phases = world
    setattr(row, field, value)
    assert await app.get(plan, "team", "gdrive:file#native") is None
    assert plan.failed and not plan.unread


@pytest.mark.parametrize("change", ["denied", "metadata_version", "revision", "expired"])
async def test_postfetch_permission_or_identity_loss_drops_fetched_text(world, change):
    app, plan, _row, _phases = world
    check = plan.check.side_effect
    count = 0

    async def changed(candidates, *, chunks=False):
        nonlocal count
        count += 1
        out = await check(candidates, chunks=chunks)
        if count == 2:
            if change == "denied":
                return []
            if change == "expired":
                plan.current = lambda _item: False
            else:
                out[0].document["version" if change == "metadata_version" else "revision"] += 1
        return out

    plan.check.side_effect = changed
    assert await app.get(plan, "team", "gdrive:file#native") is None
    assert not plan.unread


async def test_a_failed_discovery_read_fails_the_plan_closed(world):
    """Fails when the addresses are discovered in more than one read of the store's
    (`evidence.metadata` binds them a form field's worth at a time), or when a failed
    discovery read leaves the plan able to admit a copy, reads a copy's text, or names
    the failure other than as one unread mirror."""
    app, plan, _row, phases = world
    plan.discovery_sources = {
        (MIRROR, f"{i:08x}-1111-4111-8111-111111111111"): "team" for i in range(65)
    }
    calls = []

    async def broken(_org, pairs):
        calls.append(pairs)
        raise RuntimeError("private database detail")

    app.evidence.metadata.side_effect = broken
    degradations.begin()
    assert await app.get(plan, "team", "gdrive:file#native") is None
    assert [len(batch) for batch in calls] == [65]
    assert plan.failed and plan.unread
    assert degradations.current() == ["knowledge: mirror_unread"]
    assert phases == []
    plan.check.assert_not_awaited()
    app.store.contents.assert_not_awaited()


@pytest.mark.parametrize("stage", ["check", "contents"])
async def test_conditional_failure_is_atomic_without_unread(world, stage):
    app, plan, _row, _phases = world
    target = plan.check if stage == "check" else app.store.contents
    target.side_effect = RuntimeError("private failure")
    degradations.begin()
    assert await app.get(plan, "team", "gdrive:file#native") is None
    assert plan.failed and not plan.unread
    assert degradations.current() == []  # a candidate's read: no marker


async def test_cancellation_propagates(world):
    import asyncio

    app, plan, _row, _phases = world
    app.store.contents.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await app.get(plan, "team", "gdrive:file#native")
    assert not plan.failed and not plan.unread


@pytest.mark.parametrize("first", ["missing", "denied", "changed"])
async def test_another_admitted_source_survives_a_missing_or_revoked_copy(world, first):
    app, plan, row, _phases = world
    from copy import copy

    second = "22222222-2222-4222-8222-222222222222"
    plan.discovery_sources[(MIRROR, second)] = "team"
    second_row = copy(row)
    second_row.source_uri = "gdrive:file#native#" + second
    app.store.contents.side_effect = [None if first == "missing" else row, second_row]
    original_check = plan.check.side_effect
    calls = 0

    async def check(candidates, *, chunks=False):
        nonlocal calls
        calls += 1
        out = await original_check(candidates, chunks=chunks)
        for item in out:
            if item.candidate["source_uri"] == row.source_uri:
                item.document["ingested_at"] += timedelta(seconds=1)
        if calls == 2 and first == "denied":
            return []
        if calls == 2 and first == "changed":
            out[0].document["version"] += 1
        return out

    plan.check.side_effect = check
    result = await app.get(plan, "team", "gdrive:file#native")
    assert result.row is second_row
    assert not plan.failed and not plan.unread


async def test_pg_discovery_uses_current_heads_without_ch_metadata_fallback(world, monkeypatch):
    app, plan, row, _phases = world
    monkeypatch.setattr(app.pg, "enabled", lambda: True)
    head = SimpleNamespace(row={"namespace": MIRROR, "source_uri": row.source_uri})
    monkeypatch.setattr(
        app.evidence, "heads", AsyncMock(return_value={(MIRROR, row.source_uri): head})
    )
    result = await app.get(plan, "team", "gdrive:file#native")
    assert result.row is row
    app.evidence.metadata.assert_not_awaited()


async def test_prior_conditional_failure_cannot_hide_a_selected_discovery_failure(world):
    app, plan, _row, _phases = world
    plan.failed = True
    app.evidence.metadata.side_effect = RuntimeError("unconditional metadata failure")
    assert await app.get(plan, "team", "gdrive:file#native") is None
    app.evidence.metadata.assert_awaited_once()
    plan.check.assert_not_awaited()
    app.store.contents.assert_not_awaited()
    assert plan.failed and plan.unread


@pytest.mark.parametrize("newer", ["first", "second"])
async def test_newest_admitted_copy_wins_independently_of_storage_address(world, newer):
    from copy import copy

    app, plan, row, _phases = world
    second_source = "22222222-2222-4222-8222-222222222222"
    plan.discovery_sources[(MIRROR, second_source)] = "team"
    second = copy(row)
    second.source_uri = "gdrive:file#native#" + second_source
    original_check = plan.check.side_effect

    async def dated(candidates, *, chunks=False):
        out = await original_check(candidates, chunks=chunks)
        for item in out:
            is_first = item.candidate["source_uri"] == row.source_uri
            if is_first == (newer == "first"):
                item.document["ingested_at"] += timedelta(seconds=1)
        return out

    plan.check.side_effect = dated
    app.store.contents.side_effect = lambda _org, _ns, uri, *_args: (
        row if uri == row.source_uri else second
    )
    result = await app.get(plan, "team", "gdrive:file#native")
    assert result.row is (row if newer == "first" else second)
    assert app.store.contents.await_count == 1


async def test_equal_age_copy_tie_is_stable_and_matches_checked_listing(world):
    from copy import copy

    app, plan, row, _phases = world
    second_source = "22222222-2222-4222-8222-222222222222"
    plan.discovery_sources[(MIRROR, second_source)] = "team"
    second = copy(row)
    second.source_uri = "gdrive:file#native#" + second_source
    app.store.contents.return_value = second
    app.store.contents.side_effect = None
    assert (await app.get(plan, "team", "gdrive:file#native")).row is second
    assert app.store.contents.await_count == 1
