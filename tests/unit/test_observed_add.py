"""`access: observed` on `knowledge.source.add` (server/knowledge/app/sources.py): taken
only for a kind whose release proves `person_listing`, then only once every live process
runs the presenter migration, then only while this replica serves per-item paths; and
stored as observed, in the namespace's mirror, where check, rotate, sync_now and a change
of what it reads do not serve it. Its listing cadence (`kind_options.listing_cadence_s`)
on an add and an update, and its presenter counts on an administrator's inspect.

A defect these fail on: an observed source stored for a kind whose listing is not proven
per person, stored while an older build would serve a source whose `access` it does not
know, stored with mirrored sources off, without sign-in or with readiness red, a dry run
that waits on the fleet, the refusals in another order, an add stored as another
access, a repository tag refused in a mirrored source's words, a check, rotate, sync or
change of what the source reads that tells the caller to wait for an upgrade, a removal
that fails once link rows may exist, or presenter rows left behind by a removal or a
namespace's deletion; a listing cadence above half the listing bound, below a pass's
interval, or below what the source's presenters and rate need, stored; presenter counts
that do not read left out of an inspect with no note.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceCheckInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceRemoveInput,
    KnowledgeSourceRotateInput,
    KnowledgeSourceSyncNowInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import (
    conformance,
    item_links_write,
    mirror_readiness,
    mirrors,
    observed_cadence,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import observed
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_contract import PERSON_LISTING, person_listing_from
from server.knowledge.store import presenters as presenter_store
from server.observability import degradations
from server.settings import settings
from tests.unit.test_knowledge_sources import NS, ORG, SECRET, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

KEY = (ORG, NS, "design-decks")
ROLLOUT = ("OVERLOADED", "rollout_incomplete", 30)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A kind that proves `person_listing`, every process at the presenter migration,
    sign-in required, mirrored sources on and readiness green; each read recorded."""
    state: dict[str, Any] = {
        "proof": person_listing_from(True, "", True),
        "at": observed.OBSERVED_MIGRATION,
        "serving": True,
        "red": [],
        "asked": [],
    }

    def _proof(kind: str) -> Any:
        state["asked"].append(("proof", kind))
        return state["proof"]

    async def _fleet_at(ch: Any, migration: int) -> bool:
        state["asked"].append(("fleet", migration))
        return migration <= state["at"]

    def _serving_now() -> bool:
        state["asked"].append(("readiness",))
        return bool(state["serving"])

    async def _refresh() -> mirror_readiness.Readiness:
        """A fresh evaluation, kept as the answer a later reader reads, as the real one."""
        state["asked"].append(("evaluated",))
        results = tuple(
            mirror_readiness.Result(name, mirror_readiness.State.RED, f"{name} holds")
            for name in state["red"]
        )
        overall = mirror_readiness.State.RED if results else mirror_readiness.State.GREEN
        state["serving"] = overall is mirror_readiness.State.GREEN
        return mirror_readiness.Readiness(overall, results)

    monkeypatch.setattr(conformance, "kind_person_listing", _proof)
    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(mirror_readiness, "serving_now", _serving_now)
    monkeypatch.setattr(mirror_readiness, "refresh", _refresh)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    return state


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value.to_detail()


def test_an_observed_add_is_stored_observed_and_read_by_its_presenters(
    fake: _Store, world: dict[str, Any]
) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(access="observed")))
    src = fake.rows[KEY]
    assert src.access == domain.OBSERVED_ACCESS and domain.is_observed(src)
    assert out.access_rule is not None
    assert out.access_rule.reader_policy == domain.POLICY_PRESENTERS_LISTED
    # The handler's own fleet check, then readiness, then the add's gate on its shapes.
    assert world["asked"][:4] == [
        ("proof", "gdrive"),
        ("fleet", observed.OBSERVED_MIGRATION),
        ("readiness",),
        ("fleet", observed.OBSERVED_MIGRATION),
    ]
    # The answer kept for the call admits: readiness is not evaluated again.
    assert ("evaluated",) not in world["asked"]


def test_a_kind_whose_listing_is_not_proven_is_refused_first(
    fake: _Store, world: dict[str, Any]
) -> None:
    """Fails when the refusal waits on the fleet or readiness, names neither the word nor
    the failed probe, or anything is probed or stored."""
    world["proof"] = person_listing_from(False, "failed:revocation:still_listed", None)
    world["at"] = 0
    world["serving"] = False
    refused = _refusal(app.handle_knowledge_source_add(_add(access="observed")))
    assert (refused["code"], refused["reason"]) == ("BAD_CONFIG", "capability_missing")
    assert refused["word"] == PERSON_LISTING
    assert refused["probe"] == "revocation" and "gdrive" in refused["message"]
    assert world["asked"] == [("proof", "gdrive")]
    assert fake.rows == {} and fake.probes == []


def test_a_kind_with_no_release_proof_names_the_reason(fake: _Store, world: dict[str, Any]) -> None:
    world["proof"] = person_listing_from(False, "no_release_proof", None)
    refused = _refusal(app.handle_knowledge_source_add(_add(access="observed")))
    assert (refused["reason"], refused["probe"]) == ("capability_missing", "no_release_proof")


def test_an_observed_add_waits_for_every_process_and_its_dry_run_does_not(
    fake: _Store, world: dict[str, Any]
) -> None:
    """Fails when an observed source is stored while an older build runs, or the fleet
    gate falls after readiness, or a dry run waits."""
    world["at"] = observed.OBSERVED_MIGRATION - 1
    world["serving"] = False
    world["red"] = ["fleet_mark"]
    refused = _refusal(app.handle_knowledge_source_add(_add(access="observed")))
    assert (refused["code"], refused["reason"], refused["retry_after_s"]) == ROLLOUT
    assert ("readiness",) not in world["asked"]
    assert fake.rows == {} and fake.probes == []
    world["serving"] = True
    out = asyncio.run(app.handle_knowledge_source_add(_add(access="observed", dry_run=True)))
    assert out.dry_run and fake.rows == {}
    assert out.access_rule is not None
    assert out.access_rule.reader_policy == domain.POLICY_PRESENTERS_LISTED


def test_an_observed_add_is_refused_while_readiness_is_red(
    fake: _Store, world: dict[str, Any]
) -> None:
    world["serving"] = False
    world["red"] = ["sinks_checked", "fleet_mark"]
    refused = _refusal(app.handle_knowledge_source_add(_add(access="observed")))
    assert (refused["code"], refused["reason"]) == ("PRECONDITION_FAILED", "mirror_readiness_red")
    assert refused["red"] == ["sinks_checked", "fleet_mark"]
    assert refused["setting"] == mirror_readiness.SWITCH
    assert "mirror readiness" in refused["next_step"]
    assert world["asked"].count(("evaluated",)) == 1
    assert fake.rows == {} and fake.probes == []


def test_an_observed_add_after_readiness_turned_green_answers_what_it_stored(
    fake: _Store, world: dict[str, Any]
) -> None:
    """Fails when an add that the fresh evaluation admits leaves the kept answer red, so
    the stored source answers `reader_policy: unavailable` beside the add that stored it,
    or when readiness is evaluated more than once."""
    world["serving"] = False
    out = asyncio.run(app.handle_knowledge_source_add(_add(access="observed")))
    assert fake.rows[KEY].access == domain.OBSERVED_ACCESS
    assert out.access_rule is not None
    assert out.access_rule.reader_policy == domain.POLICY_PRESENTERS_LISTED
    assert world["asked"].count(("evaluated",)) == 1


@pytest.mark.parametrize("off", ["switch", "auth"])
def test_an_observed_add_is_refused_with_mirrored_sources_off_or_no_sign_in(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, off: str
) -> None:
    if off == "switch":
        monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", False)
    else:
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    refused = _refusal(app.handle_knowledge_source_add(_add(access="observed", dry_run=True)))
    assert (refused["code"], refused["reason"]) == ("PRECONDITION_FAILED", "mirrored_sources_off")
    assert fake.rows == {}


def test_a_connected_add_takes_no_observed_access(fake: _Store, world: dict[str, Any]) -> None:
    refused = _refusal(
        app.handle_knowledge_source_add(_add(access="observed", credential_mode="connected"))
    )
    assert (refused["code"], refused["reason"]) == ("BAD_CONFIG", "access")
    assert world["asked"] == []


def test_an_observed_add_takes_no_repository_tag(fake: _Store, world: dict[str, Any]) -> None:
    """Fails when the refusal calls an observed source a mirrored one, or comes after a
    check or a store request."""
    add = _add(access="observed", repo="acme/handbook")
    refused = _refusal(app.handle_knowledge_source_add(add))
    assert (refused["code"], refused["message"]) == (
        "BAD_CONFIG",
        "repo: a source whose copies live in the namespace's mirror takes no repository tag",
    )
    assert world["asked"] == [] and fake.rows == {}


@pytest.mark.parametrize(
    "call",
    [
        lambda: app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name=KEY[2])
        ),
        lambda: app.handle_knowledge_source_rotate(
            KnowledgeSourceRotateInput(org=ORG, namespace=NS, name=KEY[2], credential=SECRET)
        ),
        lambda: app.handle_knowledge_source_sync_now(
            KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name=KEY[2])
        ),
        lambda: app.handle_knowledge_source_update(
            KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name=KEY[2], include=["pdf"])
        ),
    ],
    ids=["check", "rotate", "sync_now", "update"],
)
def test_an_observed_source_takes_no_turn_under_its_credential(
    fake: _Store, world: dict[str, Any], call: Any
) -> None:
    """Only its presenters' accounts list an observed source. Fails when one of these ops
    tells the caller to wait for an upgrade, or calls the source one read per item whose
    sync passes keep it current."""
    asyncio.run(app.handle_knowledge_source_add(_add(access="observed")))
    refused = _refusal(call())
    assert refused["code"] == "SOURCE_NOT_SERVED"
    assert refused["message"] == app._OBSERVED_FIXED.format(name=KEY[2])


def test_removing_an_observed_source_deletes_who_presented_to_it(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a removed source keeps its presenters' login handles and connection ids,
    or when removing another source deletes presenter rows."""
    deleted = _presenters_deleted(monkeypatch)
    asyncio.run(app.handle_knowledge_source_add(_add(access="observed")))
    asyncio.run(app.handle_knowledge_source_add(_add(name="plain")))
    for name in ("plain", "design-decks"):
        body = KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name=name, confirm=name)
        asyncio.run(app.handle_knowledge_source_remove(body))
    assert deleted == [(ORG, fake.rows[KEY].source_id)]


def _presenters_deleted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Each (org, source id) whose presenter rows are deleted, in order."""
    deleted: list[tuple[str, str]] = []

    async def _delete(org: str, source_id: str, **_: Any) -> None:
        deleted.append((org, source_id))

    monkeypatch.setattr(presenter_store, "delete_of_source", _delete)
    return deleted


def test_deleting_the_namespace_deletes_who_presented_to_its_observed_sources(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace's deletion retires an observed source and keeps its
    presenters' login handles and connection ids, or deletes another source's rows."""
    deleted = _presenters_deleted(monkeypatch)
    asyncio.run(app.handle_knowledge_source_add(_add(access="observed")))
    asyncio.run(app.handle_knowledge_source_add(_add(name="plain")))
    asyncio.run(app.deactivate_namespace_sources(ORG, NS))
    assert not fake.rows[KEY].active
    assert deleted == [(ORG, fake.rows[KEY].source_id)]


@pytest.mark.parametrize("mirror", ["", "docs~mirror"])
def test_removing_an_observed_source_retracts_its_links_where_its_copies_live(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mirror: str
) -> None:
    """Once link rows may exist, the removal reads the namespace's live mirror, as for a
    mirrored source whose registry row names none, and retracts the rows keyed by the
    source's id there; with no mirror it retracts nothing and still removes the source.
    Fails when the removal answers 500 for an observed source."""
    deleted = _presenters_deleted(monkeypatch)
    retracted: list[tuple[str, str, str]] = []

    async def _opened() -> bool:
        return True

    async def _live_mirror(org: str, namespace: str) -> str:
        return mirror

    async def _retract(org: str, namespace: str, key: str, *_: Any, **__: Any) -> int:
        retracted.append((org, namespace, key))
        return 0

    monkeypatch.setattr(item_links_write, "links_open", _opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", _opened)
    monkeypatch.setattr(mirrors, "live_mirror", _live_mirror)
    monkeypatch.setattr(item_links_write.store, "retract_source_rows", _retract)
    asyncio.run(app.handle_knowledge_source_add(_add(access="observed")))
    sid = fake.rows[KEY].source_id
    body = KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name=KEY[2], confirm=KEY[2])
    asyncio.run(app.handle_knowledge_source_remove(body))
    # before anything is written, and again once the source is retired
    assert set(retracted) == ({(ORG, mirror, sid)} if mirror else set())
    assert not fake.rows[KEY].active and deleted == [(ORG, sid)]


def test_an_inspect_notes_the_presenter_counts_it_could_not_read(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an administrator's inspect of an observed source is not answered the
    presenter counts, or when a failed read of them fails the inspect, answers counts, or
    leaves `observed` out with no note in `degraded`."""
    asyncio.run(app.handle_knowledge_source_add(_add(access="observed")))
    counts = observed_cadence.Summary(
        presenters=3,
        stale=1,
        waiting=2,
        in_progress=1,
        cadence_s=3600,
        smallest_cadence_s=1800,
        listing_requests_per_day=144,
    )
    read: list[Any] = [counts]

    async def _summary(src: Any) -> observed_cadence.Summary:
        if isinstance(read[0], Exception):
            raise read[0]
        return read[0]

    async def _admin(self: Any, src: Any) -> bool:
        return True

    monkeypatch.setattr(observed_cadence, "summary", _summary)
    monkeypatch.setattr(app._WorkerViewer, "admin", _admin)
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=KEY[2])

    async def inspect_noted() -> tuple[Any, list[str]]:
        degradations.begin()
        return await app.handle_knowledge_source_inspect(body), degradations.current()

    seen, noted = asyncio.run(inspect_noted())
    assert seen.observed is not None
    assert seen.observed.model_dump() == dataclasses.asdict(counts)
    assert not any("observed_unread" in n for n in noted)

    read[0] = RuntimeError("store down")
    seen, noted = asyncio.run(inspect_noted())
    assert seen.observed is None and seen.name == KEY[2]
    assert any(n.startswith("knowledge.source.inspect: observed_unread") for n in noted)


# An observed page store source of one page.
WIKI = ("wiki", "notion", [{"type": "page", "id": "11111111-1111-4111-8111-111111111111"}])


def _wiki(**kw: Any) -> Any:
    name, kind, items = WIKI
    body = _add(name=name, kind=kind, config=None, items=items, access="observed", **kw)
    return app.handle_knowledge_source_add(body)


def _wiki_update(**kw: Any) -> Any:
    body = KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name=WIKI[0], **kw)
    return app.handle_knowledge_source_update(body)


@pytest.fixture
def bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A two-hour listing bound, so a cadence of an hour at most, and 900 s passes, a
    sixth of each starting the mirrored sources."""
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 7200)
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 900)
    monkeypatch.setattr(settings, "knowledge_source_sync_max_pass_seconds", 600)


@pytest.mark.usefixtures("bounds")
def test_an_observed_add_with_a_cadence_past_its_bounds_is_refused_and_stores_nothing(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an add stores a cadence above half the listing bound, past which a
    presenter's last listing stops admitting them before the next, or one below a pass's
    interval, which no pass lists at."""
    above = _refusal(_wiki(kind_options={"listing_cadence_s": 3660}))
    assert (above["code"], above["reason"]) == ("BAD_CONFIG", "kind_options")
    assert "at most 3,600 s" in above["message"]
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 1200)
    below = _refusal(_wiki(kind_options={"listing_cadence_s": 900}))
    assert (below["code"], below["reason"], below["binds"], below["smallest_s"]) == (
        "VALIDATION_FAILED",
        "cadence_unmeetable",
        "turns",
        1200,
    )
    assert not fake.rows
    asyncio.run(_wiki(kind_options={"listing_cadence_s": 1200}))
    assert fake.rows[(ORG, NS, "wiki")].kind_options["listing_cadence_s"] == 1200


@pytest.mark.usefixtures("bounds")
def test_an_observed_update_below_what_its_presenters_and_rate_need_is_refused(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an update stores a cadence the source cannot list every presenter at,
    waiting ones included: 19 listings of 100 requests, four at once at 3 a second, take
    1,900 s of the twelfth of each cadence they start in, so 1,920 s is the smallest. Or
    when an observed source refuses the update of the options only it takes, which its
    listing pass reads, or takes another change sent with them."""

    async def _tally(org: str, source_id: str, **_: Any) -> presenter_store.Tally:
        return presenter_store.Tally(
            presenting=15,
            waiting=4,
            fresh=15,
            in_progress=0,
            listing_requests=100,
            waiting_since=None,
        )

    async def _no_items(src: Any) -> int:
        return 0

    monkeypatch.setattr(presenter_store, "tally", _tally)
    monkeypatch.setattr(observed_cadence, "_stored_items", _no_items)
    asyncio.run(_wiki())
    key = (ORG, NS, "wiki")
    fake.rows[key] = dataclasses.replace(
        fake.rows[key], rate_budget={"declared_rps": 3.0, "burst": 1}
    )
    refused = _refusal(_wiki_update(kind_options={"listing_cadence_s": 1800}))
    assert (refused["code"], refused["reason"], refused["binds"], refused["smallest_s"]) == (
        "VALIDATION_FAILED",
        "cadence_unmeetable",
        "rate",
        1920,
    )
    assert "listing_cadence_s" not in fake.rows[key].kind_options
    asyncio.run(_wiki_update(kind_options={"listing_cadence_s": 1920}))
    assert fake.rows[key].kind_options["listing_cadence_s"] == 1920
    other = {"listing_cadence_s": 2400, "unshare_bound_s": 7200}
    assert _refusal(_wiki_update(kind_options=other))["code"] == "SOURCE_NOT_SERVED"
    assert fake.rows[key].kind_options["listing_cadence_s"] == 1920
