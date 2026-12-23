"""The dry run of a change that lapses removals (`namespace_labels.lapse_preview`) and of
`grants.revoke` (`grants._revoke_preview`): each target the caller reads with its
estimated rows, and no trace of a target it does not read, whose reply is the same
bytes whatever that target holds.

The world: collection `n` granted to everyone, with the child `n2`, which inherits it,
and the child `n3`, which holds its own grant. Rows of `t1` and `t2` carry removals of
them; the caller reads `t1` and not `t2`."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz, namespace_labels, sharing
from server.auth.namespace_labels import LabelStateUnavailable
from server.core.label_scope import GrantChange, Primitives, Removal
from server.identity.api.models_grants import GrantsRevokeInput
from server.identity.app import grants
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
WORLD = Primitives(
    everyone_direct=frozenset({"n", "n3"}),
    parent={"n": "", "n2": "n", "n3": "n"},
    depth=8,
)
REVOKE = GrantChange("revoke", "n", subject="everyone")


class Summary:
    """The removal summary and what the dry run asked of it."""

    def __init__(self, *entries: Removal) -> None:
        self.entries = list(entries)
        self.named: list[set[str]] = []

    async def naming(self, org: str, names: Any) -> tuple[Removal, ...]:
        self.named.append(set(names))
        return tuple(r for r in self.entries if r.namespace in set(names))

    async def of(self, org: str, targets: Any) -> tuple[Removal, ...]:
        return tuple(r for r in self.entries if r.target in set(targets))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    reach: dict[str, bool | None] = {"t1": True}
    summary = Summary()

    async def primitives(org: str, names: Any) -> Primitives:
        return WORLD

    async def tree(org: str) -> sharing.Tree:
        return sharing.Tree(parent=dict(WORLD.parent))

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        return reach.get(namespace, False)

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "entries_naming", summary.naming)
    monkeypatch.setattr(namespace_labels, "entries_of", summary.of)
    monkeypatch.setattr(sharing, "tree", tree)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    return summary, reach


async def test_a_target_the_caller_reads_is_listed_with_its_estimate(world: Any) -> None:
    summary, _ = world
    summary.entries = [
        Removal("t1", "n", 0, "everyone", est_rows=4),
        Removal("t1", "n2", 0, "everyone", est_rows=3),
        Removal("t1", "n3", 0, "everyone", est_rows=5),
        # A cleared entry still lapses, and adds nothing to the estimate.
        Removal("t1", "n", 1, "everyone", est_rows=9, cleared=True),
    ]
    assert await namespace_labels.lapse_preview(ORG, REVOKE) == ([("t1", 7)], False)
    # The revoke of a parent reaches every collection below it.
    assert summary.named == [{"n", "n2", "n3"}]


async def test_a_target_the_caller_does_not_read_leaves_no_trace(world: Any) -> None:
    """Fails when the reply to a caller who does not read `t2` differs in any byte
    between `t2` holding no row and holding 40."""
    summary, _ = world
    replies = []
    for rows in (0, 40):
        summary.entries = [
            Removal("t1", "n", 0, "everyone", est_rows=4),
            Removal("t2", "n", 0, "everyone", est_rows=rows),
        ]
        replies.append(await namespace_labels.lapse_preview(ORG, REVOKE))
    assert replies[0] == replies[1] == ([("t1", 4)], False)


async def test_an_unverified_reach_drops_the_target(world: Any) -> None:
    summary, reach = world
    summary.entries = [Removal("t1", "n", 0, "everyone", est_rows=4)]
    reach["t1"] = None
    assert await namespace_labels.lapse_preview(ORG, REVOKE) == ([], False)


async def test_a_descendant_with_its_own_grant_is_not_listed(world: Any) -> None:
    summary, reach = world
    summary.entries = [
        Removal("t1", "n3", 0, "everyone", est_rows=5),
        Removal("t3", "n2", 0, "everyone", est_rows=2),
    ]
    reach["t3"] = True
    assert await namespace_labels.lapse_preview(ORG, REVOKE) == ([("t3", 2)], False)


async def test_the_cut_is_taken_after_the_reach_filter(world: Any) -> None:
    """Fails when targets the caller does not read count toward the bound: 400 targets,
    every other one unread, list 200 with nothing cut."""
    summary, reach = world
    names = [f"t{i:03}" for i in range(400)]
    summary.entries = [Removal(t, "n", 0, "everyone", est_rows=1) for t in names]
    reach.update({t: i % 2 == 0 for i, t in enumerate(names)})
    listed, cut = await namespace_labels.lapse_preview(ORG, REVOKE)
    assert ([t for t, _ in listed], cut) == (names[::2], False)
    reach.update(dict.fromkeys(names, True))
    listed, cut = await namespace_labels.lapse_preview(ORG, REVOKE)
    assert ([t for t, _ in listed], cut) == (names[:200], True)


async def test_a_summary_read_at_its_bound_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a read of the summary that returns as many rows as it may is taken as
    the whole summary: a dry run would undercount."""
    monkeypatch.setattr(namespace_labels, "ENTRIES_READ_MAX", 2)
    row = {
        "namespace": "t1",
        "removed_namespace": "n",
        "incarnation": 0,
        "rule": "everyone",
        "est_rows": 1,
        "cleared": 0,
    }
    ch = RecordingCH().on("FROM loom.label_removals", [row, row])
    ch.install(monkeypatch)
    with pytest.raises(LabelStateUnavailable):
        await namespace_labels.entries_naming(ORG, ["n"])
    (read,) = ch.statements(kind="query_all")
    assert "FINAL" in read.sql and read.params == {"org": ORG, "names": ["n"], "cap": 2}


async def test_a_revoke_dry_run_reports_the_rows_and_a_person_none(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    summary, _ = world
    summary.entries = [Removal("t1", "n", 0, "everyone", est_rows=4)]
    asked: list[GrantChange] = []
    real = namespace_labels.lapse_preview

    async def preview(org: str, change: GrantChange) -> Any:
        asked.append(change)
        return await real(org, change)

    monkeypatch.setattr(namespace_labels, "lapse_preview", preview)
    out = await grants._revoke_preview(
        GrantsRevokeInput(org=ORG, namespace="n", subject="Everyone", dry_run=True), held=True
    )
    assert (out.revoked, out.dry_run, out.withheld_truncated) == (False, True, False)
    assert [(w.namespace, w.rows) for w in out.withheld] == [("t1", 4)]
    assert asked == [REVOKE]
    for subject, held in (("user:ana@example.com", True), ("everyone", False)):
        out = await grants._revoke_preview(
            GrantsRevokeInput(org=ORG, namespace="n", subject=subject, dry_run=True), held=held
        )
        assert (out.dry_run, out.withheld) == (True, [])
    assert len(asked) == 1
