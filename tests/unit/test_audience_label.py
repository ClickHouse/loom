"""A namespace's audience label comes from the reach settings it holds, the narrowest rule
first; a lookup that fails labels every namespace `unknown`, never a wider audience; one
reply costs one lookup per input, asked of its own namespaces, each read from its cache with
no statement; a lookup reads the public's and everyone's reach at once; a request keeps the
label it gave first, in every task of it; a lookup made ahead of its reads serves them, and
one started beside a read and still running when the read ends is cancelled and dropped; and
the label is the namespace's, whoever reads."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from typing import Any

import pytest

from server.auth import audience_label as al
from server.auth import context, namespace_labels, reach, sharing
from server.auth.directory import ClassificationUnavailable
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import ch, grant_cache, request_work
from server.core.diagnostics import private_work
from server.core.grant_cache import GrantMap
from server.core.ifc import DEFAULT_LABEL, UNKNOWN
from server.core.principals import EVERYONE, PERSONAL_PREFIX, PUBLIC
from server.observability import degradations
from tests.unit.principals import principal

ORG = "acme"
MIRROR = "acl-" + "0" * 24
PERSONAL = PERSONAL_PREFIX + "ana"
# The readers of the audiences' reach and of the label settings the stub stands in for.
_AUDIENCE_READS = reach.audience_reads
_LABELLED_NAMES = namespace_labels.labelled_names


@dataclass
class _Reach:
    """Stub reach settings, counting each lookup and the namespaces each audience was
    asked about; as the directory, the repositories each audience grant names, the
    org-readable repositories and each branch's trunk too."""

    restricted: frozenset[str] = frozenset()
    config_restricted: frozenset[str] = frozenset()
    public: frozenset[str] = frozenset()
    everyone: frozenset[str] = frozenset()
    default_label: frozenset[str] = frozenset()
    repositories: dict[str, frozenset[str]] = field(default_factory=dict)
    org_readable: frozenset[str] = frozenset()
    trunks: dict[str, str] = field(default_factory=dict)
    calls: dict[str, int] = field(default_factory=dict)
    asked: list[frozenset[str]] = field(default_factory=list)

    def count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1

    async def restricted_set(self, org: str) -> frozenset[str]:
        self.count("restricted_set")
        return self.restricted

    def config_classification(self, org: str, namespace: str) -> str:
        return "restricted" if namespace in self.config_restricted else "standard"

    async def audience_granted(self, org: str, grants: Collection[str]) -> frozenset[str]:
        return frozenset().union(*(self.repositories.get(g, frozenset()) for g in grants))

    async def org_readable_code_namespaces(self, org: str) -> set[str]:
        return set(self.org_readable)

    async def trunk_of(self, org: str, namespace: str) -> str:
        return self.trunks.get(namespace, "")

    async def audience_reads(
        self, org: str, namespaces: Iterable[str], audience: reach.Audience
    ) -> frozenset[str]:
        self.count(f"audience_reads:{audience.kind}")
        names = frozenset(namespaces)
        self.asked.append(names)
        granted = self.public if audience.kind == "public" else self.public | self.everyone
        return names & granted

    async def labelled_names(self, org: str) -> frozenset[str]:
        self.count("labelled_names")
        return self.default_label


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> _Reach:
    settings = _Reach()
    monkeypatch.setattr(al, "directory", lambda: settings)
    monkeypatch.setattr(reach, "audience_reads", settings.audience_reads)
    monkeypatch.setattr(namespace_labels, "labelled_names", settings.labelled_names)
    return settings


async def test_each_rule_gives_its_label(stub: _Reach) -> None:
    stub.restricted = frozenset({"vault"})
    stub.config_restricted = frozenset({"repo-vault"})
    stub.public = frozenset({"handbook", "repo-vault"})
    stub.everyone = frozenset({"all-hands"})
    stub.default_label = frozenset({"held"})
    names = ["c~derived", "held", MIRROR, "vault", "repo-vault", PERSONAL, "handbook"]
    names += ["all-hands", "team"]
    assert await al.audience_labels(ORG, names) == {
        "c~derived": "labelled",
        "held": "labelled",
        MIRROR: "item_access",
        "vault": "restricted:vault",
        "repo-vault": "restricted:repo-vault",
        PERSONAL: "personal",
        "handbook": "public",
        "all-hands": "internal",
        "team": "members",
    }


async def test_the_narrowest_rule_wins(stub: _Reach) -> None:
    """A restricted namespace granted to the public is restricted; a shadow is labelled
    whatever else holds for its name; a mirror's name is never served, so a restricted
    mirror is `item_access`."""
    stub.restricted = frozenset({"vault", "c~derived", MIRROR})
    stub.public = frozenset({"vault", "c~derived", MIRROR})
    labels = await al.audience_labels(ORG, ["vault", "c~derived", MIRROR])
    assert labels == {"vault": "restricted:vault", "c~derived": "labelled", MIRROR: "item_access"}


@pytest.mark.parametrize("fails", ["restricted_set", "audience_reads", "labelled_names"])
async def test_a_lookup_that_fails_labels_every_namespace_unknown(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """The classification, the grant map or the label state unread: every namespace of the
    call is `unknown`, never `members` or a wider label, and nothing is raised."""
    stub.public = frozenset({"handbook"})
    error = {
        "restricted_set": ClassificationUnavailable("unread"),
        "audience_reads": ConnectionError("grants unread"),
        "labelled_names": LabelStateUnavailable(),
    }[fails]

    async def raises(*args: object) -> None:
        raise error

    targets = {"restricted_set": stub, "audience_reads": reach, "labelled_names": namespace_labels}
    target = targets[fails]
    monkeypatch.setattr(target, fails, raises)
    with degradations.scoped():
        labels = await al.audience_labels(ORG, ["handbook", "team", "c~derived"])
        noted = degradations.current()
    assert labels == dict.fromkeys(["handbook", "team", "c~derived"], UNKNOWN)
    assert [n.split(" (")[0] for n in noted] == ["audience_label: labels_unknown"]


async def test_each_answer_served_an_unknown_label_notes_it(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A render that is discarded takes its notes along: the next answer of the request,
    served the `unknown` label the request's lookup gave, notes it again, the same note."""

    async def unread(*args: object) -> None:
        raise LabelStateUnavailable()

    monkeypatch.setattr(namespace_labels, "labelled_names", unread)
    request_work.begin()
    notes = []
    for _ in range(2):
        with degradations.scoped():
            assert await al.audience_labels(ORG, ["team"]) == {"team": UNKNOWN}
            notes.append(degradations.current())
    assert stub.calls["restricted_set"] == 1
    assert notes[0] == notes[1] and len(notes[0]) == 1


async def test_a_hundred_namespaces_cost_one_lookup_per_input(stub: _Reach) -> None:
    """Each audience is asked about the call's namespaces alone, once."""
    names = [f"team-{i}" for i in range(100)]
    labels = await al.audience_labels(ORG, names)
    assert set(labels.values()) == {DEFAULT_LABEL}
    assert stub.calls == {
        "restricted_set": 1,
        "audience_reads:public": 1,
        "audience_reads:everyone": 1,
        "labelled_names": 1,
    }
    assert stub.asked == [frozenset(names)] * 2


async def test_one_lookup_derives_the_configured_code_entries_once(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each namespace's classification reads the configured code entries, whose
    derivation parses the configuration and reads every clone directory: a lookup of three
    namespaces through the wired directory derives them once, not once a namespace."""
    from server.auth import directory
    from server.code.domain.index import repos
    from server.identity.app.directory import IdentityDirectory

    wired = IdentityDirectory()
    monkeypatch.setattr(directory, "_directory", wired)
    monkeypatch.setattr(stub, "config_classification", wired.config_classification)
    derived: list[int] = []
    parse = repos._configured_from_env

    def configured_from_env(config: Any, errors: dict[str, str]) -> Any:
        derived.append(1)
        return parse(config, errors)

    monkeypatch.setattr(repos, "_configured_from_env", configured_from_env)

    labels = await al.audience_labels(ORG, ["team-a", "team-b", "team-c"])

    assert set(labels.values()) == {DEFAULT_LABEL}
    assert len(derived) == 1


async def test_every_input_of_a_label_is_read_from_its_cache_alone(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a label makes a statement: each audience's reach is read whole
    (`reach.audience_reads`) from the cached collection tree and grant maps and from the
    directory, which keeps its own snapshot (the stub here), and the default labels from
    the org's cached label settings, which read no namespace's incarnation."""
    monkeypatch.setattr(reach, "audience_reads", _AUDIENCE_READS)
    monkeypatch.setattr(namespace_labels, "labelled_names", _LABELLED_NAMES)
    monkeypatch.setattr("server.auth.directory.directory", lambda: stub)
    stub.repositories = {PUBLIC: frozenset({"site"})}
    stub.org_readable = frozenset({"tools"})
    stub.trunks = {"site@fix": "site"}
    collections = ["handbook", "all-hands", "team", "held"]
    cached: dict[str, object] = {
        grant_cache.COLLECTIONS: sharing.Tree(parent=dict.fromkeys(collections, "")),
        namespace_labels.KIND: namespace_labels._state_of(
            [{"namespace": "held", "default_label": ["other"]}]
        ),
    }
    maps = {PUBLIC: {"handbook": 1}, EVERYONE: {"all-hands": 1, "held": 1}}
    statements: list[object] = []

    async def org_value(kind: str, org: str, load: object) -> object:
        return cached[kind]

    async def grant_map(org: str, subject: str) -> GrantMap:
        return GrantMap(ranks=maps.get(subject, {}))

    def client() -> None:
        statements.append(client)
        raise AssertionError("a label made a statement")

    monkeypatch.setattr(grant_cache, "org_value", org_value)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(ch, "get_client", client)
    names = ["held", "handbook", "site", "site@fix", "all-hands", "tools", "team"]
    assert await al.audience_labels(ORG, names) == {
        "held": "labelled",
        "handbook": "public",
        "site": "public",
        "site@fix": "public",
        "all-hands": "internal",
        "tools": "internal",
        "team": "members",
    }
    assert statements == []


async def test_a_lookup_ahead_of_the_reads_serves_them_and_notes_nothing(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The items of a read of several documents: one lookup of every namespace ahead of
    the reads, each of which labels one, and no note until an answer serves an `unknown`
    label."""
    request_work.begin()
    await al.look_up(ORG, ["team", "handbook", "all-hands"])
    for ns in ("team", "handbook"):
        assert await al.audience_label(ORG, ns) == "members"
    assert stub.calls["restricted_set"] == 1

    async def unread(*args: object) -> None:
        raise LabelStateUnavailable()

    monkeypatch.setattr(namespace_labels, "labelled_names", unread)
    request_work.begin()
    with degradations.scoped():
        await al.look_up(ORG, ["team"])
        assert degradations.current() == []
        assert await al.audience_label(ORG, "team") == UNKNOWN
        assert len(degradations.current()) == 1


async def test_a_request_keeps_its_labels_and_the_next_request_reads_again(
    stub: _Reach,
) -> None:
    request_work.begin()
    assert await al.audience_label(ORG, "team") == "members"
    stub.public = frozenset({"team"})
    # The same request: no second lookup, the label it gave stays.
    assert await al.audience_labels(ORG, ["team"]) == {"team": "members"}
    assert stub.calls["restricted_set"] == 1
    # Only the namespaces it did not label yet are read.
    assert await al.audience_labels(ORG, ["team", "handbook"]) == {
        "team": "members",
        "handbook": "members",
    }
    assert stub.calls["restricted_set"] == 2
    request_work.begin()  # the next request
    assert await al.audience_label(ORG, "team") == "public"
    assert stub.calls["restricted_set"] == 3


async def test_a_label_a_task_gave_holds_for_the_requests_other_tasks(stub: _Reach) -> None:
    """A search runs each section in a task of its own: the label the first section's
    task gave is the one its sibling and the request itself read."""
    request_work.begin()

    async def section() -> dict[str, str]:
        return await al.audience_labels(ORG, ["team"])

    assert await asyncio.create_task(section()) == {"team": "members"}
    stub.public = frozenset({"team"})
    assert await asyncio.create_task(section()) == {"team": "members"}
    assert await al.audience_label(ORG, "team") == "members"
    assert stub.calls["restricted_set"] == 1


async def test_a_request_keeps_its_labels_under_private_work(stub: _Reach) -> None:
    """A marked search renders under private work, which hides the request's diagnostics:
    its labels are still the request's, read once."""
    request_work.begin()
    with private_work():
        assert await al.audience_label(ORG, "team") == "members"
        stub.public = frozenset({"team"})
        assert await al.audience_label(ORG, "team") == "members"
    assert await al.audience_label(ORG, "team") == "members"
    assert stub.calls["restricted_set"] == 1


def _paused(stub: _Reach, monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold each lookup in its first read until released: (started, release)."""
    started, release = asyncio.Event(), asyncio.Event()
    unpaused = stub.restricted_set

    async def paused(org: str) -> frozenset[str]:
        started.set()
        await release.wait()
        return await unpaused(org)

    monkeypatch.setattr(stub, "restricted_set", paused)
    return started, release


async def test_tasks_that_label_one_namespace_at_once_share_one_lookup(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sections labelling the same namespace together: one lookup, whose label both
    answer, and a section cancelled while it waits leaves the lookup to the other."""
    request_work.begin()
    started, release = _paused(stub, monkeypatch)
    first = asyncio.create_task(al.audience_labels(ORG, ["team"]))
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(al.audience_labels(ORG, ["team", "handbook"]))
    third = asyncio.create_task(al.audience_label(ORG, "team"))
    await asyncio.sleep(0)
    first.cancel()
    stub.public = frozenset({"team", "handbook"})
    release.set()
    assert await second == {"team": "public", "handbook": "public"}
    assert await third == "public"
    assert first.cancelled()
    assert stub.calls["restricted_set"] == 2  # "team" once, "handbook" once


async def test_two_callers_of_one_namespace_see_one_label(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer of every namespace reading for itself and a person who reads one of them,
    reading for a group that reads both: each label is the namespace's, a label its grants
    decide read as the group for the second (`refine`), and neither caller's reach is an
    input."""
    stub.everyone = frozenset({"all-hands"})
    group = reach.Audience("group", "g", "group:g")

    async def group_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({"all-hands", "team"})

    monkeypatch.setattr(reach, "_namespaces", group_reads)
    callers = [
        (principal("writer", namespaces=("*",)), reach.Reach(ORG)),
        (
            principal("viewer", namespaces=("all-hands",), service_account=False),
            reach.Reach(ORG, mode="delegated", person="ana", audience=group),
        ),
    ]
    seen = []
    try:
        for auth, bound in callers:
            request_work.begin()
            context.set_current_auth(auth)
            with reach.bound(bound):
                seen.append(await al.audience_labels(ORG, ["all-hands", "team"]))
    finally:
        context.set_current_auth(None)
    assert seen == [
        {"all-hands": "internal", "team": "members"},
        {"all-hands": "internal", "team": "group:g"},
    ]
    assert stub.calls["restricted_set"] == 2


async def test_the_public_and_everyone_reach_are_read_at_once(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a lookup reads everyone's reach only once the public's is read: each read
    here waits until the other has started."""
    stub.public = frozenset({"handbook"})
    stub.everyone = frozenset({"all-hands"})
    asked: list[str] = []
    both = asyncio.Event()
    unpaused = stub.audience_reads

    async def together(
        org: str, namespaces: Iterable[str], audience: reach.Audience
    ) -> frozenset[str]:
        asked.append(audience.kind)
        if len(asked) == 2:
            both.set()
        await both.wait()
        return await unpaused(org, namespaces, audience)

    monkeypatch.setattr(reach, "audience_reads", together)
    labels = await asyncio.wait_for(al.audience_labels(ORG, ["handbook", "all-hands", "team"]), 1)
    assert sorted(asked) == ["everyone", "public"]
    assert labels == {"handbook": "public", "all-hands": "internal", "team": "members"}


async def test_a_reach_read_that_fails_stops_the_other(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the public's reach read failing leaves everyone's reading on: the lookup
    labels every namespace `unknown`, and the other read has stopped when it answers."""
    reading = asyncio.Event()
    stopped: list[str] = []

    async def reads(
        org: str, namespaces: Iterable[str], audience: reach.Audience
    ) -> frozenset[str]:
        if audience.kind == "public":
            await asyncio.wait_for(reading.wait(), 1)
            raise ConnectionError("grants unread")
        reading.set()
        try:
            await asyncio.sleep(60)
        finally:
            stopped.append(audience.kind)
        return frozenset()

    monkeypatch.setattr(reach, "audience_reads", reads)
    with degradations.scoped():
        labels = await asyncio.wait_for(al.audience_labels(ORG, ["handbook", "team"]), 1)
    assert labels == dict.fromkeys(["handbook", "team"], UNKNOWN)
    assert stopped == ["everyone"]


async def test_a_lookup_beside_a_read_runs_while_it_reads_and_serves_its_labels(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the lookup waits for the read to ask for a label, when the read looks
    its namespace up a second time, or when the block drops the lookup it finished."""
    request_work.begin()
    started, release = _paused(stub, monkeypatch)
    with al.looking_up(ORG, ["team"]):
        await asyncio.wait_for(started.wait(), 1)  # while the read does its own work
        release.set()
        assert await al.audience_label(ORG, "team") == "members"
    assert await al.audience_label(ORG, "team") == "members"
    assert stub.calls["restricted_set"] == 1


@pytest.mark.parametrize("ends", ["served_nothing", "raised", "cancelled"])
async def test_a_lookup_still_running_when_its_block_ends_is_cancelled_and_dropped(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """Fails when a read that served nothing to label, failed or was cancelled leaves its
    lookup reading on, or leaves the cancelled lookup for a later label of the request."""
    request_work.begin()
    started, release = _paused(stub, monkeypatch)
    parked = asyncio.Event()

    async def read() -> None:
        with al.looking_up(ORG, ["team"]):
            await asyncio.wait_for(started.wait(), 1)
            if ends == "raised":
                raise RuntimeError("the read failed")
            if ends == "cancelled":
                parked.set()
                await asyncio.Event().wait()

    task = asyncio.create_task(read())
    await asyncio.wait_for(started.wait(), 1)
    if ends == "cancelled":
        await asyncio.wait_for(parked.wait(), 1)
        task.cancel()
    with contextlib.suppress(RuntimeError, asyncio.CancelledError):
        await task
    lookups = request_work.audience_label_lookups()
    assert (ORG, "team") not in lookups
    release.set()
    await asyncio.sleep(0)
    assert stub.calls == {}  # the cancelled lookup read no further
    assert await al.audience_label(ORG, "team") == "members"
    assert stub.calls["restricted_set"] == 1


async def test_a_block_leaves_running_a_lookup_another_read_started(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a block ending cancels or drops the lookup a sibling read of the request
    started and still waits on, also when the block asked for one more namespace."""
    request_work.begin()
    started, release = _paused(stub, monkeypatch)
    sibling = asyncio.create_task(al.audience_label(ORG, "team"))
    await asyncio.wait_for(started.wait(), 1)
    lookups = request_work.audience_label_lookups()
    held = lookups[(ORG, "team")]
    with al.looking_up(ORG, ["team", "handbook"]):
        pass
    assert lookups.get((ORG, "team")) is held and (ORG, "handbook") not in lookups
    release.set()
    assert await sibling == "members"
    assert stub.calls["restricted_set"] == 1


async def test_a_lookup_beside_a_read_fails_as_a_direct_one_does(
    stub: _Reach, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a lookup begun beside the read, failing on the label state, gives the
    read anything but what a direct lookup gives: every namespace `unknown`, one note once
    an answer serves it, never an empty map."""

    async def unread(*args: object) -> None:
        raise LabelStateUnavailable()

    monkeypatch.setattr(namespace_labels, "labelled_names", unread)
    served = []
    for beside in (False, True):
        request_work.begin()
        ahead = al.looking_up(ORG, ["team", "handbook"]) if beside else contextlib.nullcontext()
        with degradations.scoped(), ahead:
            await asyncio.sleep(0)
            assert ((ORG, "team") in request_work.audience_label_lookups()) is beside
            labels = await al.audience_labels(ORG, ["team", "handbook"])
            served.append((labels, degradations.current()))
    assert served[0] == served[1]
    assert served[1][0] == {"team": UNKNOWN, "handbook": UNKNOWN}
    assert len(served[1][1]) == 1


async def test_a_lookup_beside_a_read_is_kept_under_private_work(stub: _Reach) -> None:
    """A marked search renders under private work, where the request's lookups are still
    kept: the lookup begun there serves the read's labels."""
    request_work.begin()
    with private_work(), al.looking_up(ORG, ["team"]):
        await asyncio.sleep(0)
        assert stub.calls["restricted_set"] == 1
        assert await al.audience_label(ORG, "team") == "members"
    assert stub.calls["restricted_set"] == 1


async def test_outside_a_request_a_block_starts_no_lookup(stub: _Reach) -> None:
    with request_work.bind(None), al.looking_up(ORG, ["team"]):
        await asyncio.sleep(0)
        assert stub.calls == {}
