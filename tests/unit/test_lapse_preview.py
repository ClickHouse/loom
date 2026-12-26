"""The dry run of a change that lapses removals (`namespace_labels.lapse_preview`) and of
`grants.revoke` (`grants._revoke_preview`): each target the caller reads with its
estimated rows, and no trace of a target it does not read, whose reply is the same
bytes whatever that target holds. The org facts the rule reads (`primitives`) come from
the grants, the collection tree, the label state and the directory.

The world: collection `n` granted to everyone, with the child `n2`, which inherits it,
and the child `n3`, which holds its own grant. Rows of `t1` and `t2` carry removals of
them; the caller reads `t1` and not `t2`."""

from __future__ import annotations

import asyncio
import math
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest

from server.auth import authz, directory, namespace_labels, sharing
from server.auth.namespace_labels import LabelStateUnavailable
from server.code.app import repo_audience
from server.core import grant_cache, request_work
from server.core.errors import AuthInsufficientError, PreconditionFailedError
from server.core.grant_cache import GrantMap
from server.core.label_scope import GrantChange, Primitives, Removal, Withheld
from server.core.principals import EVERYONE, PUBLIC
from server.identity.api.models_grants import GrantsRevokeInput, WithheldTarget
from server.identity.app import grants, token_grants
from server.identity.domain.grants import GrantState
from server.identity.store import grants as grants_repo
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
WORLD = Primitives(
    everyone_direct=frozenset({"n", "n3"}),
    parent={"n": "", "n2": "n", "n3": "n"},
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
        Removal("t1", "n3", 0, "everyone", est_rows=5),
        # `n2` inherits the grant, so its entry lapses newly too; cleared, it adds nothing
        # to the estimate and leaves the place counted.
        Removal("t1", "n2", 0, "everyone", est_rows=9, cleared=True),
    ]
    assert await namespace_labels.lapse_preview(ORG, REVOKE) == (
        [("t1", 4, True, {"everyone": 4})],
        False,
    )
    # The revoke of a parent reaches every collection below it.
    assert summary.named == [{"n", "n2", "n3"}]


async def test_a_target_whose_entries_no_count_reached_is_listed_as_not_counted(
    world: Any,
) -> None:
    """Fails when a place with a newly lapsing entry no count has estimated yet is dropped
    from the dry run, or listed as if its estimate were whole; a place whose every entry a
    count cleared is not listed."""
    summary, reach = world
    reach.update({"t2": True, "t3": True})
    summary.entries = [
        Removal("t1", "n", 0, "everyone", est_rows=4),
        Removal("t1", "n2", 0, "everyone"),
        Removal("t2", "n", 0, "everyone"),
        Removal("t3", "n", 0, "everyone", cleared=True),
    ]
    assert await namespace_labels.lapse_preview(ORG, REVOKE) == (
        [("t1", 4, False, {"everyone": 4}), ("t2", 0, False, {"everyone": 0})],
        False,
    )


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
    assert replies[0] == replies[1] == ([("t1", 4, True, {"everyone": 4})], False)


async def test_an_unverified_reach_drops_the_target_and_marks_the_request(world: Any) -> None:
    """Fails when a target whose grant could not be read is listed, or leaves the request
    unmarked, so an outage counts as a whole answer; a target the caller does not read
    marks nothing."""
    summary, reach = world
    summary.entries = [Removal("t1", "n", 0, "everyone", est_rows=4)]
    bag = request_work.begin()
    reach["t1"] = False
    assert await namespace_labels.lapse_preview(ORG, REVOKE) == ([], False)
    assert not bag.answered_unverified
    reach["t1"] = None
    assert await namespace_labels.lapse_preview(ORG, REVOKE) == ([], False)
    assert bag.answered_unverified


async def test_a_descendant_with_its_own_grant_is_not_listed(world: Any) -> None:
    summary, reach = world
    summary.entries = [
        Removal("t1", "n3", 0, "everyone", est_rows=5),
        Removal("t3", "n2", 0, "everyone", est_rows=2),
    ]
    reach["t3"] = True
    assert await namespace_labels.lapse_preview(ORG, REVOKE) == (
        [("t3", 2, True, {"everyone": 2})],
        False,
    )


async def test_the_cut_is_taken_after_the_reach_filter(world: Any) -> None:
    """Fails when targets the caller does not read count toward the bound: 400 targets,
    every other one unread, list 200 with nothing cut."""
    summary, reach = world
    names = [f"t{i:03}" for i in range(400)]
    summary.entries = [Removal(t, "n", 0, "everyone", est_rows=1) for t in names]
    reach.update({t: i % 2 == 0 for i, t in enumerate(names)})
    listed, cut = await namespace_labels.lapse_preview(ORG, REVOKE)
    assert ([w.target for w in listed], cut) == (names[::2], False)
    reach.update(dict.fromkeys(names, True))
    listed, cut = await namespace_labels.lapse_preview(ORG, REVOKE)
    assert ([w.target for w in listed], cut) == (names[:200], True)


async def test_the_gate_is_not_asked_past_the_targets_the_reply_lists(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a dry run over 2,000 targets the caller reads asks the gate about every
    one of them, or all at once, to list 200: it asks in order, a batch at a time, and
    stops after the batch that lists more than the bound."""
    summary, _ = world
    names = [f"t{i:04}" for i in range(2000)]
    summary.entries = [Removal(t, "n", 0, "everyone", est_rows=1) for t in names]
    asked: list[str] = []
    running = peak = 0

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool:
        nonlocal running, peak
        asked.append(namespace)
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)
        running -= 1
        return True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    listed, cut = await namespace_labels.lapse_preview(ORG, REVOKE)
    assert ([w.target for w in listed], cut) == (names[:200], True)
    # The batches up to the one that lists the 201st target, and no more.
    batch = namespace_labels._GATE_CHECKS_AT_ONCE
    assert (asked, peak) == (names[: math.ceil(201 / batch) * batch], batch)


# A repository the public reads by its audience grants, `code-a`, with the branch
# `code-a-1` that takes its readers; `n` is a collection everyone in the org reads.
_REPOSITORY = Primitives(
    everyone_direct=frozenset({"n"}),
    parent={"n": ""},
    code=frozenset({"code-a", "code-a-1"}),
    audience_public=frozenset({"code-a", "code-a-1"}),
)


@pytest.fixture
def repository(world: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """`world` over `_REPOSITORY`, whose directory names the branch of `code-a`."""

    async def primitives(org: str, names: Any) -> Primitives:
        return _REPOSITORY

    async def state(org: str) -> namespace_labels._OrgState:
        return namespace_labels._state_of([])

    branches = SimpleNamespace(
        inheriting_branches=lambda org, trunks: (
            {"code-a": ("code-a-1",)} if "code-a" in trunks else {}
        )
    )
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(directory, "_directory", branches)
    return world


async def test_dropping_public_from_a_repositorys_audience_lists_its_branchs_places(
    repository: Any,
) -> None:
    """Fails when dropping `public` from `code-a`'s audience grants leaves out a place
    whose rows carry a `public` removal of the branch that takes its readers, or lists one
    whose removal rests on a namespace the change leaves public."""
    summary, reach = repository
    reach["t2"] = True
    summary.entries = [
        Removal("t1", "code-a", 0, "public", est_rows=3),
        Removal("t2", "code-a-1", 0, "public", est_rows=2),
        Removal("t1", "code-b", 0, "public", est_rows=7),
    ]
    change = GrantChange("audience", "code-a", audience_public=False)
    assert await namespace_labels.lapse_preview(ORG, change) == (
        [("t1", 3, True, {"public": 3}), ("t2", 2, True, {"public": 2})],
        False,
    )
    assert summary.named == [{"code-a", "code-a-1"}]


async def test_adding_public_to_a_repositorys_audience_lists_the_everyone_removals_in_it(
    repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row of the branch `code-a-1` written from `n`, which everyone in the org reads,
    carries a removal of `n`. Fails when the public reaching the repository, its branch
    included, leaves that row served to a reader of the branch who cannot read `n`."""
    summary, reach = repository

    async def primitives(org: str, names: Any) -> Primitives:
        return replace(_REPOSITORY, audience_public=frozenset())

    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    reach["code-a-1"] = True
    summary.entries = [Removal("code-a-1", "n", 0, "everyone", est_rows=4)]
    change = GrantChange("audience", "code-a", audience_public=True)
    assert await namespace_labels.lapse_preview(ORG, change) == (
        [("code-a-1", 4, True, {"everyone": 4})],
        False,
    )


async def test_an_audience_change_previews_only_a_change_of_public(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `code.repo.set_access`'s dry run lists no rows for a change that adds or
    drops `public`, or reads the summary for one that only changes the groups."""
    asked: list[GrantChange] = []

    async def preview(org: str, change: GrantChange) -> Any:
        asked.append(change)
        return [Withheld("t1", 4, False, {"public": 4})], True

    monkeypatch.setattr(namespace_labels, "lapse_preview", preview)

    def change(old: tuple[str, ...], new: tuple[str, ...]) -> repo_audience.Change:
        return repo_audience.Change(None, old, new)

    groups = change(("group:a",), ("group:a", "group:b"))
    assert await repo_audience.withheld(ORG, "code-a", groups) == ([], False)
    assert await repo_audience.withheld(ORG, "code-a", change((PUBLIC,), ("group:a",))) == (
        [WithheldTarget(namespace="t1", rows=4, counted=False, by_rule={"public": 4})],
        True,
    )
    await repo_audience.withheld(ORG, "code-a", change((), (PUBLIC,)))
    assert asked == [
        GrantChange("audience", "code-a", audience_public=False),
        GrantChange("audience", "code-a", audience_public=True),
    ]


async def test_the_entries_a_confirm_hashes_are_every_lapsing_one_uncut(world: Any) -> None:
    """Fails when `lapse_entries` leaves out an entry the dry run counts past its cut of
    200 places, or one a count cleared, which still lapses, or names one of a place the
    caller does not read: the hash would then miss an entry that starts to lapse, or tell
    its absence."""
    summary, reach = world
    names = [f"t{i:03}" for i in range(202)]
    reach.update(dict.fromkeys(names, True))
    reach["t000"] = False
    summary.entries = [
        *(Removal(t, "n", 0, "everyone", est_rows=1) for t in names),
        Removal("t000", "n2", 0, "everyone", cleared=True),
        Removal("t001", "n2", 0, "everyone"),
        Removal("t002", "n2", 0, "everyone", est_rows=7, cleared=True),
        Removal("t203", "n2", 0, "everyone", cleared=True),
    ]
    reach["t203"] = True
    _, cut = await namespace_labels.lapse_preview(ORG, REVOKE)
    entries = await namespace_labels.lapse_entries(ORG, REVOKE)
    assert cut is True
    assert sorted(entries) == sorted(
        [
            *((f"{t}:n#0", "everyone") for t in names[1:]),
            ("t001:n2#0", "everyone"),
            ("t002:n2#0", "everyone"),
            ("t203:n2#0", "everyone"),
        ]
    )


async def test_one_read_answers_the_hashed_entries_and_the_preview_alike(world: Any) -> None:
    """Fails when `lapse_decision`, the one read a dry run hashes and counts from, answers
    other entries than `lapse_entries` or other places than `lapse_preview`: past the cut,
    with an entry a count cleared, and with a place the caller does not read."""
    summary, reach = world
    names = [f"t{i:03}" for i in range(202)]
    reach.update(dict.fromkeys(names, True))
    reach["t000"] = False
    summary.entries = [
        *(Removal(t, "n", 0, "everyone", est_rows=1) for t in names),
        Removal("t001", "n2", 0, "everyone", est_rows=7, cleared=True),
        Removal("t300", "n2", 0, "everyone", cleared=True),
    ]
    reach["t300"] = True
    entries, preview = await namespace_labels.lapse_decision(ORG, REVOKE)
    assert entries == await namespace_labels.lapse_entries(ORG, REVOKE)
    assert preview == await namespace_labels.lapse_preview(ORG, REVOKE)
    assert preview[1] is True and ("t300:n2#0", "everyone") in entries


async def test_a_count_that_clears_an_entry_leaves_the_hashed_entries_as_they_were(
    world: Any,
) -> None:
    """Fails when the entries a confirm hashes follow a count: a recount that clears an
    entry, or a labelled write that stores it again uncleared, would refuse a confirm
    though nothing the decision rested on changed."""
    summary, _ = world
    summary.entries = [
        Removal("t1", "n", 0, "everyone", est_rows=4),
        Removal("t1", "n2", 0, "everyone", est_rows=3),
    ]
    before = sorted(await namespace_labels.lapse_entries(ORG, REVOKE))
    assert before == [("t1:n#0", "everyone"), ("t1:n2#0", "everyone")]
    summary.entries = [
        Removal("t1", "n", 0, "everyone", cleared=True),
        Removal("t1", "n2", 0, "everyone", est_rows=3, cleared=True),
    ]
    assert sorted(await namespace_labels.lapse_entries(ORG, REVOKE)) == before
    assert await namespace_labels.lapse_preview(ORG, REVOKE) == ([], False)


class _Directory:
    """The configured code namespaces: `code-x` org-readable, `code-y` not, and
    `code-r` restricted though its flag says org-readable. The audience grants of `code-y`
    name the public, and its branch `code-y-1` takes its readers; `code-z` keeps its own,
    which name a group. With `unread`, the audience grants cannot be read."""

    _entries: ClassVar[dict[str, SimpleNamespace]] = {
        "code-x": SimpleNamespace(classification="internal", org_readable=True),
        "code-y": SimpleNamespace(classification="internal", org_readable=False),
        "code-y-1": SimpleNamespace(classification="internal", org_readable=False),
        "code-z": SimpleNamespace(classification="internal", org_readable=False),
        "code-r": SimpleNamespace(classification="restricted", org_readable=True),
    }

    def __init__(self, *, unread: bool = False) -> None:
        self.unread = unread
        self.asked: list[list[str]] = []

    def code_entry(self, org: str, namespace: str) -> SimpleNamespace | None:
        return self._entries.get(namespace)

    async def audience_granted(self, org: str, grants: Any) -> frozenset[str]:
        self.asked.append(list(grants))
        if self.unread:
            raise directory.ClassificationUnavailable("the audience grants could not be read")
        return frozenset({"code-y"}) if PUBLIC in grants else frozenset({"code-z"})

    def inheriting_branches(self, org: str, trunks: Any) -> dict[str, tuple[str, ...]]:
        return {"code-y": ("code-y-1",)} if "code-y" in trunks else {}


async def test_the_facts_are_read_from_the_grants_the_tree_and_the_label_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `primitives` counts a grant that is not live, or one on a name outside
    the collection tree; mixes the grants to everyone and to the public; or misses a code
    namespace, its org-readable mark, a default label, a working namespace or an
    incarnation. The names a working namespace's default label holds are asked too, since
    the public reaches it through them. Fails too when a write's grant facts read an
    incarnation, a statement every labelled write would pay for nothing."""
    tree = {"col-a": "", "col-b": "col-a", "col-c": ""}
    grants = {
        # A revoked grant (rank 0), and a grant on a name the tree does not hold, add none.
        EVERYONE: GrantMap(ranks={"col-a": 3, "col-c": 0, "team": 2}),
        PUBLIC: GrantMap(ranks={"col-c": 1, "col-gone": 1}),
    }

    async def load(org: str) -> namespace_labels._OrgState:
        settings_rows = [{"namespace": "w", "default_label": ["code-x"], "working_for": ["sa:x"]}]
        return namespace_labels._state_of(settings_rows)

    asked: list[list[str]] = []

    async def incarnations(org: str, names: Any) -> dict[str, int]:
        asked.append(list(names))
        return {"code-r": 2}

    async def tree_of(org: str) -> sharing.Tree:
        return sharing.Tree(parent=dict(tree))

    async def grant_map(org: str, subject: str) -> GrantMap:
        return grants[subject]

    grant_cache.clear()
    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(namespace_labels, "_incarnations", incarnations)
    monkeypatch.setattr(sharing, "tree", tree_of)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(directory, "_directory", _Directory())
    try:
        written = await namespace_labels.target_grants(ORG, "t", ["col-b", "code-x", "code-r"])
        # A write's facts read no incarnation: its label takes them from its evidence.
        assert asked == []
        p = await namespace_labels.primitives(ORG, ["w", "code-y-1", "code-z", "code-r", "t"])
    finally:
        grant_cache.clear()
    assert (written.granted_everyone, written.org_readable) == ({"col-b", "code-x"}, {"code-x"})
    assert (p.everyone_direct, p.public_direct, dict(p.parent)) == ({"col-a"}, {"col-c"}, tree)
    assert (p.code, p.org_readable) == ({"code-x", "code-y-1", "code-z", "code-r"}, {"code-x"})
    assert (dict(p.default_label), p.working_for) == ({"w": ("code-x",)}, {"w"})
    # The public reads `code-y-1` through its trunk's audience grants, and not `code-z`,
    # whose grants name a group.
    assert (dict(p.incarnations), p.audience_public) == ({"code-r": 2}, {"code-y-1"})
    # The incarnations are read by key, of the names asked alone.
    assert asked == [["code-r", "code-y-1", "code-z", "t", "w"]]


async def test_the_audience_grants_are_read_only_for_code_and_refuse_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the facts of names that hold no code namespace read the repositories'
    audience grants, or when grants that cannot be read decide a removal instead of
    refusing it."""

    async def load(org: str) -> namespace_labels._OrgState:
        return namespace_labels._state_of([])

    async def incarnations(org: str, names: Any) -> dict[str, int]:
        return {}

    async def tree_of(org: str) -> sharing.Tree:
        return sharing.Tree(parent={})

    async def grant_map(org: str, subject: str) -> GrantMap:
        return GrantMap(ranks={})

    unread = _Directory(unread=True)
    grant_cache.clear()
    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(namespace_labels, "_incarnations", incarnations)
    monkeypatch.setattr(sharing, "tree", tree_of)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(directory, "_directory", unread)
    try:
        assert (await namespace_labels.primitives(ORG, ["t", "n"])).audience_public == set()
        assert unread.asked == []
        with pytest.raises(LabelStateUnavailable):
            await namespace_labels.primitives(ORG, ["t", "code-y"])
    finally:
        grant_cache.clear()


@pytest.mark.parametrize(("least", "held_max", "cap"), [(200, 100, 200), (2, 100, 101)])
async def test_a_summary_read_at_its_bound_refuses(
    monkeypatch: pytest.MonkeyPatch, least: int, held_max: int, cap: int
) -> None:
    """Fails when a read of the summary that returns as many rows as it may is taken as
    the whole summary, so a dry run would undercount; or when the bound stays below one
    entry past a raised `label_removals_max`, so a read of an org within the setting would
    refuse."""
    monkeypatch.setattr(namespace_labels, "ENTRIES_READ_MAX", least)
    monkeypatch.setattr(settings, "label_removals_max", held_max)
    row = {
        "namespace": "t1",
        "removed_namespace": "n",
        "incarnation": 0,
        "rule": "everyone",
        "est_rows": 1,
        "cleared": 0,
    }
    ch = RecordingCH().on("FROM loom.label_removals", [row] * (cap - 1), times=1)
    ch.on("FROM loom.label_removals", [row] * cap)
    ch.install(monkeypatch)
    assert len(await namespace_labels.entries_naming(ORG, ["n"])) == cap - 1
    with pytest.raises(LabelStateUnavailable):
        await namespace_labels.entries_naming(ORG, ["n"])
    reads = ch.statements(kind="query_all")
    assert all("FINAL" in read.sql for read in reads)
    assert [read.params for read in reads] == [{"org": ORG, "names": ["n"], "cap": cap}] * 2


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
    assert [(w.namespace, w.rows, w.counted, w.by_rule) for w in out.withheld] == [
        ("t1", 4, True, {"everyone": 4})
    ]
    assert asked == [REVOKE]
    for subject, held in (("user:ana@example.com", True), ("everyone", False)):
        out = await grants._revoke_preview(
            GrantsRevokeInput(org=ORG, namespace="n", subject=subject, dry_run=True), held=held
        )
        assert (out.dry_run, out.withheld) == (True, [])
    assert len(asked) == 1


class _Grants:
    """The grant store a revoke reads and writes, and what it was asked to do."""

    def __init__(self, role: str = "viewer", admins: int = 2) -> None:
        self.row = GrantState.from_row(
            {"role": role, "status": "active", "granted_by": "ops", "pending_role": None}
        )
        self.admins = admins
        self.lasting_admins = admins
        self.inserted: list[dict[str, Any]] = []
        self.cascaded: list[Any] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def live_rows(org: str, namespace: str, subject: str) -> Any:
            return [(subject, self.row)], False

        async def count_active_admins(org: str, namespace: str, *, lasting: bool = False) -> int:
            return self.lasting_admins if lasting else self.admins

        async def insert_row(row: dict[str, Any], **_: Any) -> None:
            self.inserted.append(row)

        async def cascade(*args: Any, **kw: Any) -> None:
            self.cascaded.append((args, kw))

        monkeypatch.setattr(grants, "_live_grant_rows", live_rows)
        monkeypatch.setattr(grants_repo, "count_active_admins", count_active_admins)
        monkeypatch.setattr(grants_repo, "insert_row", insert_row)
        monkeypatch.setattr(token_grants, "cascade_revoke_to_created_tokens", cascade)


async def test_a_revoke_dry_run_writes_nothing(world: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `grants.revoke` with `dry_run` writes a grant row or runs the cascade to
    the tokens the subject minted: a dry run never revokes."""
    summary, _ = world
    summary.entries = [Removal("t1", "n", 0, "everyone", est_rows=4)]
    store = _Grants()
    store.install(monkeypatch)
    out = await grants.revoke_grant(
        GrantsRevokeInput(org=ORG, namespace="n", subject="everyone", dry_run=True)
    )
    assert (out.revoked, out.dry_run, [w.namespace for w in out.withheld]) == (False, True, ["t1"])
    assert (store.inserted, store.cascaded) == ([], [])


async def test_a_revoke_dry_run_refuses_where_the_revoke_does(
    world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a dry run answers a revoke the caller may not make: one `may_take`
    refuses, one that takes the namespace's last admin, or one that takes its last admin
    whose grant does not expire."""
    store = _Grants()
    store.install(monkeypatch)

    def refuses(row: GrantState) -> None:
        raise AuthInsufficientError("this bot may not revoke that grant")

    asked = GrantsRevokeInput(org=ORG, namespace="n", subject="everyone", dry_run=True)
    with pytest.raises(AuthInsufficientError):
        await grants.revoke_grant(asked, refuses)
    store.row = GrantState.from_row(
        {"role": "admin", "status": "active", "granted_by": "ops", "pending_role": None}
    )
    store.admins, store.lasting_admins = 2, 1  # the other admin's grant expires
    with pytest.raises(PreconditionFailedError, match="whose grant does not expire"):
        await grants.revoke_grant(asked)
    store.row = replace(store.row, expires_at=datetime(2099, 1, 1))
    store.admins = 1
    with pytest.raises(PreconditionFailedError, match="is the only admin"):
        await grants.revoke_grant(asked)
    assert (store.inserted, store.cascaded) == ([], [])
