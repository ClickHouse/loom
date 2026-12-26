"""The leak probe reads a qualification turn's access probe through the read path a search
takes (`source_access.probe_plan`, then `ReadPlan.check`): it proves
`document_permissions` only when the member alone reads the copy, and not past the
source's bound on a list's age. The registry, the mirror, the copy's row and the clock
are the fakes of `test_assigned_mirror_read_plan.py`."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import timedelta
from typing import Any

import pytest

from server.core.ch import current_query_tag, set_query_tag
from server.knowledge.app import leak_probe
from server.knowledge.app import source_access as app
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_mirror_read_plan import MIRROR, NOW, NS, URI, _source, _World
from tests.unit.test_assigned_mirror_read_plan import world as world  # the fixture

CANARY = leak_probe.new_canary().model_dump()
_MINUTE_AGO = (NOW - timedelta(minutes=1)).isoformat()


@pytest.fixture(autouse=True)
def _no_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe reads as its own readers: a plan that asks the directory fails closed, and
    the probe that ran it fails with it."""

    async def refused(*_: Any, **__: Any) -> Any:
        raise AssertionError("the probe asked the directory for a reader")

    monkeypatch.setattr(app, "resolve_reader", refused)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Whether the mirror holds the probe's copy, as the probe's first read finds it."""
    held: dict[str, Any] = {"row": {"source_uri": URI}}

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> Any:
        assert (namespace, uri) == (MIRROR, URI)
        return held["row"]

    monkeypatch.setattr(leak_probe.documents, "get_one", get_one)
    return held


def _list(**fields: Any) -> AccessList:
    named = {"emails": (CANARY["member"],), "groups": (CANARY["group"],)}
    return AccessList(**{**named, "checked_at": _MINUTE_AGO, **fields})


def _homed() -> KnowledgeSource:
    return dataclasses.replace(_source(), mirror=MIRROR)


def _probe(src: KnowledgeSource | None = None) -> tuple[str, str]:
    homed = src or _homed()

    async def run() -> Any:
        with acting_as(principal("writer", subject="sa:fleet:scout", namespaces=(NS,))):
            return await leak_probe.probe(homed, URI, CANARY)

    result = asyncio.run(run())
    assert result.word == "document_permissions"
    return result.outcome, result.reason


def test_a_copy_only_its_member_reads_proves_the_word(
    world: _World, stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy whose list names the member and the group alone is not proven,
    when one of the probe's own reads runs under another query tag than the probe's, as
    one after a `check` would under the check's, when the probe reads the registry for
    each reader's plan rather than once, or when the commit's tag is not its own again
    once the probe ends."""
    tags: list[tuple[str, str]] = []
    registry, copy_row = world.active_sources, leak_probe.documents.get_one

    async def active_sources(*args: Any, **kwargs: Any) -> Any:
        tags.append(("registry", current_query_tag()))
        return await registry(*args, **kwargs)

    async def get_one(*args: Any, **kwargs: Any) -> Any:
        tags.append(("copy", current_query_tag()))
        return await copy_row(*args, **kwargs)

    monkeypatch.setattr(app.store, "active_sources", active_sources)
    monkeypatch.setattr(leak_probe.documents, "get_one", get_one)
    world.access = _list()

    async def run() -> tuple[str, str]:
        set_query_tag("knowledge.source.worker.commit")
        with acting_as(principal("writer", subject="sa:fleet:scout", namespaces=(NS,))):
            result = await leak_probe.probe(_homed(), URI, CANARY)
        return result.outcome, current_query_tag()

    assert asyncio.run(run()) == ("proven", "knowledge.source.worker.commit")
    # One read starts the three plans; each plan's own refresh in its check keeps the
    # check's tag.
    checked = [("registry", "knowledge.mirror.check")] * 3
    assert tags == [("copy", leak_probe.ROUTE), ("registry", leak_probe.ROUTE), *checked]
    # The member is read as a mirror reader reads, with no listing.
    assert world.listing_reads == [[]] * len(world.listing_reads)


@pytest.mark.parametrize(
    ("access", "case"),
    [
        # A list that admits the probe's whole domain admits a reader it does not name.
        ({"domains": ("probe.invalid",)}, "non_member"),
        ({"anyone": True}, "non_member"),
        # A list that names another reader alone keeps the member out.
        ({"emails": ("ann@example.com",), "groups": ()}, "member"),
    ],
)
def test_a_list_served_to_the_wrong_reader_fails_by_its_case(
    world: _World, stored: dict[str, Any], access: dict[str, Any], case: str
) -> None:
    world.access = _list(**access)
    assert _probe() == ("failed", f"leak_probe:{case}")


def test_a_reader_named_like_the_group_is_never_its_member(
    world: _World, stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader whose sign-in subject is the group's name is served a copy the
    group may read: a group is a membership, never a name."""
    monkeypatch.setattr(app, "canonical_subject", _named_as_itself)
    world.access = _list(owner=CANARY["group"])
    assert _probe() == ("failed", "leak_probe:unmapped")


async def _named_as_itself(org: str, principal: str, **_: Any) -> str:
    return principal


def test_a_read_path_that_serves_a_list_past_its_bound_fails(
    world: _World, stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the probe does not judge the member's copy past the source's bound."""
    world.access = _list()
    judged: list[Any] = []
    original = app.ReadPlan.current_evidence

    def ageless(self: app.ReadPlan, item: app.AccessEvidence, *, at: Any = None) -> bool:
        judged.append(at)
        return True if at is not None else original(self, item)

    monkeypatch.setattr(app.ReadPlan, "current_evidence", ageless)
    assert _probe() == ("failed", "leak_probe:stale_served")
    # One second past the bound the source's assignment holds, from the list's time.
    assert NOW - timedelta(minutes=1) + timedelta(seconds=7201) in judged


def test_a_probe_the_mirror_does_not_hold_or_outside_a_mirror_proves_nothing(
    world: _World, stored: dict[str, Any]
) -> None:
    world.access = _list()
    stored["row"] = None
    assert _probe() == ("failed", "leak_probe:not_stored")
    assert _probe(_source()) == ("failed", "leak_probe:not_stored")  # no mirror known
    assert _probe(_source(access=NAMESPACE_ACCESS, bound=None)) == (
        "failed",
        "leak_probe:namespace_wide",
    )


def test_a_plan_that_binds_no_source_proves_nothing(
    world: _World, stored: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a plan whose reads bound no source, so it refuses every reader, passes
    the readers it should refuse; the failure is logged by its case."""
    world.access = _list(anyone=True)
    world.lookup_error = RuntimeError("registry unreadable")
    with caplog.at_level(logging.WARNING, logger=leak_probe.__name__):
        assert _probe() == ("failed", "leak_probe:unread")
    assert caplog.messages == [
        "source leak probe failed org=acme namespace=docs source=notes case=unread"
    ]


@pytest.mark.parametrize("failing", ["registry", "copy"])
def test_a_read_of_the_probe_that_raises_fails_the_word_and_not_the_commit(
    world: _World,
    stored: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    """Fails when a read of the probe's own that raises, outside the check that catches
    its own, reaches the commit, or is read as anything but `unread`."""

    async def refused(*_: Any, **__: Any) -> Any:
        raise OSError("ClickHouse did not answer")

    world.access = _list()
    if failing == "registry":
        monkeypatch.setattr(app.store, "active_sources", refused)
    else:
        monkeypatch.setattr(leak_probe.documents, "get_one", refused)
    with caplog.at_level(logging.WARNING, logger=leak_probe.__name__):
        assert _probe() == ("failed", "leak_probe:unread")
    assert caplog.messages == [
        "source leak probe read failed: OSError",
        "source leak probe failed org=acme namespace=docs source=notes case=unread",
    ]


def test_a_member_served_by_a_source_with_no_bound_proves_nothing(
    world: _World, stored: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the member's copy is judged against any bound but its own source's: a
    plan that holds none for it cannot say the copy stops being served."""
    world.access = _list()
    check = app.ReadPlan.check

    async def unbound(self: app.ReadPlan, candidates: Any, **kwargs: Any) -> Any:
        admitted = await check(self, candidates, **kwargs)
        self.document_bounds.clear()
        return admitted

    monkeypatch.setattr(app.ReadPlan, "check", unbound)
    assert _probe() == ("failed", "leak_probe:unread")


def test_each_probe_is_new_and_no_reader_can_hold_it() -> None:
    first, second = leak_probe.new_canary(), leak_probe.new_canary()
    assert first.document_id != second.document_id
    for canary in (first, second):
        assert canary.member.endswith("@probe.invalid")
        assert canary.group.removeprefix("probe-unmapped-") == canary.document_id.removeprefix(
            "loom-canary-"
        )
