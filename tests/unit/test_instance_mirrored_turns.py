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


def _run() -> Any:
    return SimpleNamespace(
        ch=None,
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


@pytest.mark.asyncio
async def test_a_mapped_turn_keeps_both_the_item_and_the_person(monkeypatch) -> None:
    from server.cli import instance_mirrored as m

    target = label_scope.ItemRef("acl-" + "a" * 24, "doc:one")
    calls = []

    async def bind(ch, org, names, items):
        assert (org, names) == ("b", {"docs": "west"})
        return (target,)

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
    exported = await m.portable(ch, row, {old: "docs"})
    assert exported[0][:3] == ["docs", "manual", "doc:one#fragment"]
    target = {"docs": "west"}
    assert await m._bind(ch, "b", target, exported) == (items[1],)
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
