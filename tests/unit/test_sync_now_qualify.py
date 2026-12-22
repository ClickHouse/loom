"""`knowledge.source.sync_now` with `qualify`: a namespace admin asks the worker's next turn
of an assigned source to qualify its spec. It goes alone, reaches only a source assigned
to a worker subject, waits on the contract view until a turn reports on it, and the next
claim names it as the reason."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import KnowledgeSourceSyncNowInput
from server.knowledge.app import conformance, contract_view
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.contract_choice import CardContract
from server.knowledge.domain.source_worker_schedule import QUALIFY_REQUESTED_KEY
from server.knowledge.domain.sources import KnowledgeSource
from server.transport import arg_check
from tests.unit.principals import acting_as, principal
from tests.unit.test_source_worker_ops import (
    HOME,
    ORG,
    _claim,
    _done,
    _qualification,
    _World,
)
from tests.unit.test_source_worker_ops import world as world  # the fixture


def _ask(role: str = "admin", name: str = "notes", **fields: Any) -> Any:
    async def call() -> Any:
        with acting_as(principal(role, subject="ada", namespaces=(HOME,))):
            return await source_ops.handle_knowledge_source_sync_now(
                KnowledgeSourceSyncNowInput(org=ORG, namespace=HOME, name=name, **fields)
            )

    return asyncio.run(call())


def _refusal(call: Any) -> tuple[int, str, str]:
    with pytest.raises(LoomServerError) as refused:
        call()
    detail = refused.value.to_detail()
    return refused.value.status_code, detail["code"], str(detail.get("reason", ""))


def test_a_request_waits_until_the_turn_it_starts_reports(world: _World) -> None:
    """Fails when a namespace admin's request is not recorded with a plain sync request
    beside it, when the next claim does not name it as the reason, when the view does not
    show it to an admin alone, or when it outlives the report of the turn that ran it."""
    src = world.assign()
    world.tick(3600)
    answer = _ask(qualify=True)
    assert (answer.name, answer.enabled, answer.copies) == ("notes", True, "kept")
    detail = world.detail()
    stamp = world.now.isoformat(timespec="microseconds")
    assert detail[QUALIFY_REQUESTED_KEY] == stamp
    assert (detail["requested_at"], detail["full"]) == (stamp, False)
    admin = contract_view.view(src, detail, CardContract(), admin=True)
    reader = contract_view.view(src, detail, CardContract(), admin=False)
    assert admin.qualify_requested_at == world.now and reader.qualify_requested_at is None
    claimed = _claim()
    assert claimed.source.qualify is not None and claimed.source.qualify.reason == "request"
    world.tick(60)
    assert _done(claimed.claim, qualification=_qualification()).qualification == "stored"
    after = world.detail()
    assert conformance.requested(after, conformance.spec_digest(src)) is None
    assert QUALIFY_REQUESTED_KEY not in after
    assert contract_view.view(src, after, CardContract(), admin=True).qualify_requested_at is None


def test_a_request_made_while_a_turn_runs_waits_for_the_next_turn(world: _World) -> None:
    """Fails when the report of a turn claimed before a request answers that request,
    when a word that turn lost names the request as why it ran, or when the next claim
    does not run the request."""
    src = world.assign()
    digest = conformance.spec_digest(src)
    assert _done(_claim().claim, qualification=_qualification()).qualification == "stored"
    world.tick(86_400)
    nightly = _claim()
    assert nightly.source.qualify is not None and nightly.source.qualify.reason == "nightly"
    world.tick(60)
    _ask(qualify=True)
    asked = world.now
    world.tick(60)
    lost = _qualification()
    lost["results"][0] = {"word": "listing", "outcome": "failed", "reason": "live:listing"}
    assert _done(nightly.claim, qualification=lost).qualification == "stored"
    after = world.detail()
    assert conformance.requested(after, digest) == asked
    owed = conformance.requalify_of(after, digest)
    assert owed is not None and owed["reason"] == "nightly"
    assert contract_view.view(src, after, CardContract(), admin=True).qualify_requested_at == asked
    world.tick(3600)
    again = _claim()
    assert again.source.qualify is not None and again.source.qualify.reason == "request"


def test_a_request_made_while_a_requested_turn_runs_starts_the_next_turn(world: _World) -> None:
    """Fails when the end of a turn a plain sync request started takes that request away
    and leaves none for a qualification asked while the turn ran, so the qualification
    waits for the source's next scheduled turn."""
    world.assign()
    assert _done(_claim().claim, qualification=_qualification()).qualification == "stored"
    world.tick(60)
    _ask("writer")
    plain = _claim()
    assert plain.status == "claimed" and plain.source.qualify is None
    world.tick(60)
    _ask(qualify=True)
    world.tick(60)
    _done(plain.claim)
    detail = world.detail()
    assert (detail["requested_at"], detail["full"]) == (
        world.now.isoformat(timespec="microseconds"),
        False,
    )
    again = _claim()
    assert again.source.qualify is not None and again.source.qualify.reason == "request"
    _done(again.claim, qualification=_qualification())
    assert "requested_at" not in world.detail()
    assert _claim().status == "none"


def test_a_request_that_lands_after_the_claim_took_its_lease_runs_once_at_the_next_claim(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a claim runs a request that landed after it took the source's turn
    lease: its last commit dates the turn from that lease, so the request would still
    wait and the next claim would run the qualification a second time."""
    src = world.assign()
    digest = conformance.spec_digest(src)
    assert _done(_claim().claim, qualification=_qualification()).qualification == "stored"
    world.tick(60)
    _ask("writer")
    read = source_ops._read_state

    async def asked_once_leased(source: KnowledgeSource) -> dict[str, str]:
        # The claim's first read of the state, a second after it took the lease.
        monkeypatch.setattr(source_ops, "_read_state", read)
        world.tick(1)
        detail = world.detail() | {QUALIFY_REQUESTED_KEY: world.now.isoformat()}
        world.states["notes"]["detail"] = json.dumps(detail)
        return await read(source)

    monkeypatch.setattr(source_ops, "_read_state", asked_once_leased)
    plain = _claim()
    assert plain.status == "claimed" and plain.source.qualify is None
    world.tick(60)
    _done(plain.claim)
    assert conformance.requested(world.detail(), digest) is not None
    again = _claim()
    assert again.source.qualify is not None and again.source.qualify.reason == "request"
    world.tick(60)
    _done(again.claim, qualification=_qualification())
    assert conformance.requested(world.detail(), digest) is None
    assert _claim().status == "none"


def test_a_second_request_keeps_the_sync_request_that_waits(world: _World) -> None:
    """Fails when a qualification request replaces a sync request that already waits, so
    a turn that started with that one could not tell it from this one."""
    world.assign()
    _ask("writer", full=True)
    waiting = world.detail()["requested_at"]
    world.tick(5)
    _ask(qualify=True)
    detail = world.detail()
    assert (detail["requested_at"], detail["full"]) == (waiting, True)
    assert detail[QUALIFY_REQUESTED_KEY] != waiting


def test_only_a_namespace_admin_asks_and_only_alone(world: _World) -> None:
    """Fails when a writer may ask for a qualification, or when `qualify` is taken beside
    `full` or `accept_absent`; neither refusal writes the state."""
    world.assign()
    status, code, _reason = _refusal(lambda: _ask("writer", qualify=True))
    assert (status, code) == (403, "AUTH_INSUFFICIENT")
    for beside in ({"full": True}, {"accept_absent": True}):
        assert _refusal(lambda beside=beside: _ask(qualify=True, **beside)) == (
            422,
            "BAD_CONFIG",
            "qualify_alone",
        )
    assert world.state_writes == 0


def test_a_source_no_qualification_turn_reaches_is_refused(world: _World) -> None:
    """Fails when a native source, whose release proves its words, a worker's source that
    no worker subject is assigned, whose request would go to the worker's refresh and
    never reach a claim, or a paused assigned source takes a request."""
    world.write(
        KnowledgeSource(org=ORG, namespace=HOME, name="drive", kind="gdrive", source_id="s-9")
    )
    world.write(
        KnowledgeSource(
            org=ORG,
            namespace=HOME,
            name="setup",
            kind="mcp",
            source_id="s-8",
            credential_mode="worker",
        )
    )
    for name in ("drive", "setup"):
        assert _refusal(lambda name=name: _ask(name=name, qualify=True)) == (
            422,
            "BAD_CONFIG",
            "qualify_not_applicable",
        )
    world.assign(paused=True)
    status, code, _reason = _refusal(lambda: _ask(qualify=True))
    assert (status, code) == (409, "SOURCE_PAUSED")
    assert world.state_writes == 0


def test_qualify_reads_as_no_misspelling_to_the_build_before() -> None:
    """Fails when `qualify` is a close match of a field the build before declares on
    `sync_now`: a replica of that build would refuse it as a misspelling rather than name
    it in `ignored_args`."""
    before = sorted(set(KnowledgeSourceSyncNowInput.model_fields) - {"qualify"})
    assert arg_check.closest_field("qualify", before) is None
