"""A selective transfer has to re-establish the same document restrictions."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import instance_bundle as bundle
from server.cli.instance_plan import NsDecision
from server.core import label_scope


def test_an_older_activity_reader_cannot_treat_restricted_turns_as_plain() -> None:
    assert "mirrored_turns" in bundle.sections(8)
    assert bundle.sections(8) - bundle.sections(7) == {"mirrored_turns"}
    assert bundle.carries_activity({"version": 8})
    assert bundle.carries_history({"version": 8, "with_memory_history": True})
    assert bundle.sections(9) == bundle.sections(8)
    assert bundle.carries_activity({"version": 9})


def _run() -> Any:
    return SimpleNamespace(
        ch=None,
        bundle=SimpleNamespace(manifest={"version": 8}),
        plan=SimpleNamespace(
            namespaces=[NsDecision("a", "docs", "b", "west", "merge")], mirrors={}
        ),
        person=lambda org, who: "user:jane" if who == "jo" else None,
        user_id=lambda org, who: "jane" if who == "jo" else None,
    )


def _record() -> dict[str, Any]:
    return {
        "items": [["docs", "manual", "doc:one", "proof"]],
        "input_namespaces": [label_scope.kept_entry("jo")],
        "user_id": "jo",
    }


@pytest.mark.parametrize(("enabled", "authenticated"), [(False, True), (True, False), (True, True)])
@pytest.mark.asyncio
async def test_restricted_turns_require_the_switch_authentication_and_the_destination_fleet(
    monkeypatch, enabled: bool, authenticated: bool
) -> None:
    from server.auth import machines
    from server.cli import instance_activity as activity
    from server.knowledge.app import mirror_readiness

    run = _run()
    run.bundle.manifest["content"] = {"a": ["docs"]}
    run.bundle.rows = lambda section: int(section == "mirrored_turns")
    monkeypatch.setattr(activity.pg, "enabled", lambda: False)
    monkeypatch.setattr(
        activity,
        "settings",
        SimpleNamespace(storage="clickhouse", auth_actually_required=lambda: authenticated),
    )
    monkeypatch.setattr(mirror_readiness, "asked", lambda: enabled)

    async def refuse(ch, migration):
        assert ch is run.ch and migration == label_scope.TURN_PER_ITEM_MIGRATION
        raise bundle.TransferRefused("destination fleet")

    monkeypatch.setattr(machines, "require_fleet", refuse)
    reason = "destination fleet" if enabled and authenticated else "mirrored turns require"
    with pytest.raises(bundle.TransferRefused, match=reason):
        await activity.transfer(run, dry=True)


@pytest.mark.asyncio
async def test_a_mapped_turn_keeps_both_the_item_and_the_person(monkeypatch) -> None:
    from server.cli import instance_mirrored as m

    target = label_scope.ItemRef("acl-" + "a" * 24, "doc:one")
    calls = []

    async def bind(ch, org, names, items):
        assert (org, names) == ("b", {"docs": "west"})
        return {target: ""}

    async def persist(org, items):
        calls.append(items)
        return label_scope.item_set_id(items)

    monkeypatch.setattr(m, "_bind", bind)

    async def handle(ctx, label, requested):
        return label.person

    monkeypatch.setattr(m.labels, "person_user", handle)
    monkeypatch.setattr(m.labels, "item_set_for", persist)
    d = NsDecision("a", "chat", "b", "chat", "merge")
    run = _run()
    dry = await m.restore(run, d, _record(), dry=True)
    label = await m.restore(run, d, _record(), dry=False)
    assert dry == label
    assert label.entries == (label_scope.kept_entry("jane"),)
    assert label.items == (target,)
    assert label.label_set_id == label_scope.label_identity(
        label.entries, label_scope.item_set_id([target])
    )
    assert calls == [(target,), (target,)]
    run.user_id = lambda org, who: "Jane"
    with pytest.raises(bundle.TransferRefused, match="exact login handle"):
        await m.restore(run, d, _record(), dry=True)
    run.plan.mirrors.clear()
    with pytest.raises(bundle.TransferRefused, match="mirror changed"):
        await m.restore(run, d, _record(), dry=False)


@pytest.mark.asyncio
async def test_a_narrower_list_still_pins_the_grants_reviewed_in_the_plan(monkeypatch):
    from server.cli import instance_mirrored as m

    target = label_scope.ItemRef("acl-" + "a" * 24, "doc:one")
    grants = "initial"

    async def bind(ch, org, names, items):
        return {target: grants}

    async def persist(org, items):
        return label_scope.item_set_id(items)

    monkeypatch.setattr(m, "_bind", bind)
    monkeypatch.setattr(m.labels, "item_set_for", persist)
    run = _run()
    run.bundle.manifest["version"] = 9
    d = NsDecision("a", "chat", "b", "chat", "merge")
    row = {**_record(), "input_namespaces": []}
    with pytest.raises(bundle.TransferRefused):
        await m.restore(run, d, row, dry=True)
    row["items"][0].append(["a" * 64, "b" * 64])
    label = await m.restore(run, d, row, dry=True)
    assert label == await m.restore(run, d, row, dry=False)
    grants = "changed"
    with pytest.raises(bundle.TransferRefused, match="mirror changed"):
        await m.restore(run, d, row, dry=False)


@pytest.mark.asyncio
async def test_wider_grants_can_defer_only_the_reviewed_turn(monkeypatch):
    from server.cli import instance_activity as activity
    from server.cli import instance_mirrored as m
    from server.cli.instance_plan import Plan
    from server.knowledge.app import conversations

    calls = []

    async def wider(*args, **kwargs):
        raise m.WiderAccess("additional grants")

    async def unexpected(*args, **kwargs):
        raise AssertionError("a deferred turn must never be written")

    monkeypatch.setattr(m, "restore", wider)
    monkeypatch.setattr(conversations, "import_turn", unexpected)
    monkeypatch.setattr(activity, "_turn", lambda *args, **kwargs: None)
    d = NsDecision("a", "chat", "b", "chat", "merge")
    run = _run()
    run.plan = Plan("bundle", {}, [d], [], [], {})
    run.count = lambda d, reason: calls.append(reason)
    row = {**_record(), "thread_id": "thread", "msg_id": "one"}
    transfer = activity._transfer_turn
    with pytest.raises(bundle.TransferRefused):
        await transfer(run, d, "key", row, dry=True, mirrored=True)
    run.plan.defer_wider_access = True
    digest = run.plan.digest
    await transfer(run, d, "key", row, dry=True, mirrored=True)
    assert run.plan.digest != digest
    assert ("a", "chat") in run.plan.deferred
    await transfer(run, d, "key", row, dry=False, mirrored=True)
    assert calls == ["turns_deferred"]
    with pytest.raises(bundle.TransferRefused):
        await transfer(run, d, "key", {**row, "msg_id": "two"}, dry=False, mirrored=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("items", [[], [["missing", "doc:one", "proof"]], [["docs", "", ""]]])
async def test_an_unbound_dependency_never_becomes_a_plain_turn(items) -> None:
    from server.cli import instance_mirrored as m

    d = NsDecision("a", "chat", "b", "chat", "merge")
    with pytest.raises(bundle.TransferRefused):
        await m.restore(_run(), d, {**_record(), "items": items}, dry=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["bot:x", "ses:x", "tok:x", "unmapped"])
async def test_a_writer_only_or_unmapped_label_cannot_lose_its_restriction(bad) -> None:
    from server.cli import instance_mirrored as m

    row = {**_record(), "input_namespaces": [label_scope.kept_entry(bad)]}
    d = NsDecision("a", "chat", "b", "chat", "merge")
    with pytest.raises(bundle.TransferRefused):
        await m.restore(_run(), d, row, dry=True)


@pytest.mark.asyncio
async def test_matching_copies_can_have_different_registration_ids(monkeypatch) -> None:
    from server.cli import instance_mirrored as m

    old, new = "acl-" + "a" * 24, "acl-" + "b" * 24
    ids = ["11111111-1111-4000-8000-123456789012", "22222222-1111-4000-8000-123456789012"]
    items = [
        label_scope.ItemRef(mir, f"doc:one#fragment#{sid}")
        for mir, sid in zip([old, new], ids, strict=True)
    ]
    active = True
    proof = "same"

    class Documents:
        async def query_all(self, sql, params, settings):
            index = int(params["org"] == "b")
            i = items[index]
            assert params["keys"] == [(i.mirror, i.source_uri)]
            return [
                dict(
                    namespace=i.mirror,
                    source_uri=i.source_uri,
                    proof=proof,
                    body=proof,
                    access_json=access,
                    tags=["source-id:" + ids[index]],
                )
            ]

    async def registrations(ch, org, names):
        return (
            [dict(namespace=names[0], name="manual", source_id=ids[int(org == "b")])]
            if active
            else []
        )

    async def live(org, names):
        return {"west": new}

    original = label_scope.item_set_id([items[0]])
    key = label_scope.label_identity([], original)

    async def carried(org, keys):
        return {keys[0]: (original, 1)}

    async def whole(org, keys):
        return {original: (items[0],)}

    monkeypatch.setattr(m, "_active", registrations)
    monkeypatch.setattr(m.mirrors, "single_live_mirrors", live)
    monkeypatch.setattr(m.label_sets, "items_carried", carried)
    monkeypatch.setattr(m.labels, "whole_item_sets", whole)
    row = dict(org="a", namespace="chat~derived", label_set_id=key, input_namespaces=[])
    ch = Documents()
    access = '{"unread":false,"emails":["jo@example.test","ana@example.test"]}'
    exported = await m.portable(ch, row, {old: "docs"})
    assert exported[0][:3] == ["docs", "manual", "doc:one#fragment"]
    target = {"docs": "west"}
    assert tuple(await m._bind(ch, "b", target, exported)) == (items[1],)
    legacy = [[*exported[0][:3], m._proof(dict(name="manual"), proof)]]
    assert legacy[0][3] != exported[0][3]
    assert await m._bind(ch, "b", target, legacy) == {items[1]: ""}
    access = '{"unread":false,"emails":["jo@example.test"]}'
    assert tuple(await m._bind(ch, "b", target, exported)) == (items[1],)
    access = '{"unread":false,"anyone":true}'
    with pytest.raises(bundle.TransferRefused, match="additional destination grants"):
        await m._bind(ch, "b", target, exported)
    access = '{"unread":false,"unexpected":true}'
    assert await m.portable(ch, row, {old: "docs"}) == []
    access = '{"unread":false,"emails":["jo@example.test"]}'
    assert await m.portable(ch, row, {}) == []
    proof = "changed"
    with pytest.raises(bundle.TransferRefused, match="reader lists"):
        await m._bind(ch, "b", target, exported)
    active = False
    with pytest.raises(bundle.TransferRefused, match="active source"):
        await m._bind(ch, "b", target, exported)
    assert await m.portable(ch, row, {old: "docs"}) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("entries", [None, False, {}, [None], ["unknown"]])
async def test_malformed_entry_list_never_means_shared(entries) -> None:
    from server.cli import instance_mirrored as m

    d = NsDecision("a", "chat", "b", "chat", "merge")
    with pytest.raises(bundle.TransferRefused, match="private label"):
        await m.restore(_run(), d, {**_record(), "input_namespaces": entries}, dry=True)


def test_reader_proofs_accept_independent_syncs_without_widening_the_list():
    from server.cli import instance_mirrored as m
    from server.knowledge.domain.access_list import AccessList

    allowed = ("ana@example.test", "jo@example.test")
    old = AccessList(emails=allowed, checked_at="2026-01-02T00:00:00Z")
    newer = AccessList(emails=allowed, checked_at="2026-01-03T00:00:00Z")
    readers = m._readers(old, "body")
    assert m._readers(newer, "body") == readers
    assert m._readers(AccessList(emails=allowed[:1]), "body") < readers
    for wider in (
        AccessList(anyone=True),
        AccessList(groups=allowed),
        AccessList(domains=("example.test",)),
        AccessList(owner=allowed[0]),
    ):
        assert not m._readers(wider, "body") <= readers
    assert m._readers(old, "other").isdisjoint(readers)
    assert not any(email in str(readers) for email in allowed)
