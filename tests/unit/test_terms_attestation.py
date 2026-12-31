"""A Drive source's terms attestation: an org admin records the content owner's written
permission, which lifts the source's 30-day limit, and withdraws it.

A defect these fail on: an attestation a namespace admin or a scoped token records, the
reference kept on the registry row or answered, an attestation that does not lift the
limit, a withdrawal that leaves a window past it, the key taken on an add or by a kind
that takes none, a write before every replica's card reads the option, and an answer
that says a removal keeps copies it purges.
"""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest
from pydantic import ValidationError as WireError

from server.auth import machines
from server.auth.jwt import AuthInfo
from server.core import instances
from server.core.errors import LoomServerError
from server.core.hashing import sha256_text
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import kinds, rolling
from server.knowledge.domain.contract_choice import CardContract
from server.knowledge.domain.mining import served_mines as is_mined
from server.knowledge.domain.rolling import Rolling
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import (
    ROLLING_MINING_MIGRATION,
    TERMS_ATTESTATION_MIGRATION,
    KnowledgeSource,
)
from server.operations.base import Role
from tests.unit.principals import acting_as
from tests.unit.test_knowledge_sources import ACK, NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixtures
from tests.unit.test_knowledge_sources import no_grant_reads as no_grant_reads

REFERENCE = "Written permission from the content owner, letter of 2026-11-02, file ACME-12"
NAME = "design-decks"


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The migration every live process runs, and each fleet read a call makes, through
    the process's cache or not."""
    state: dict[str, Any] = {"at": TERMS_ATTESTATION_MIGRATION, "asked": [], "cached": []}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return migration <= state["at"]

    async def _fleet_at_cached(migration: int) -> bool:
        state["cached"].append(migration)
        return migration <= state["at"]

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr(instances, "fleet_at_cached", _fleet_at_cached)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


def _person(*roles: Role, **fields: Any) -> AuthInfo:
    return AuthInfo(
        subject="ana@acme.com",
        org=ORG,
        namespaces=(NS,),
        roles=roles,
        is_service_account=False,
        **fields,
    )


ORG_ADMIN = _person(Role.ORG_ADMIN)
NS_ADMIN = _person(Role.ADMIN)
# An org admin's token scoped to the namespace: its authority is that namespace alone.
SCOPED_ORG_ADMIN = _person(Role.ORG_ADMIN, ns_roles=((NS, "admin"),))


def _update(**options: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name=NAME, kind_options=options)


def _attest(reference: str = REFERENCE, **options: Any) -> KnowledgeSourceUpdateInput:
    return _update(terms_attestation={"reference": reference}, **options)


def _mined(reference: str) -> KnowledgeSourceUpdateInput:
    """An attestation of `reference` sent with mining turned on."""
    options = {"terms_attestation": {"reference": reference}}
    return KnowledgeSourceUpdateInput(
        org=ORG, namespace=NS, name=NAME, kind_options=options, mine_decisions=True
    )


def _run(call: Any, auth: AuthInfo = ORG_ADMIN) -> Any:
    with acting_as(auth):
        return asyncio.run(call)


def _refusal(call: Any, auth: AuthInfo = ORG_ADMIN) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        _run(call, auth)
    return e.value.to_detail()


def _stored(fake: _Store, name: str = NAME) -> KnowledgeSource:
    return fake.rows[(ORG, NS, name)]


def _added(fake: _Store, **kw: Any) -> KnowledgeSource:
    asyncio.run(app.handle_knowledge_source_add(_add(**kw)))
    return _stored(fake, kw.get("name", NAME))


def _listed() -> Any:
    out = _run(app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS)))
    [entry] = out.sources
    return entry


def _inspected() -> Any:
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME)
    return _run(app.handle_knowledge_source_inspect(body))


def test_an_org_admin_records_an_attestation_that_lifts_the_limit(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None
) -> None:
    before = _added(fake)
    assert kinds.ceiling_of(before) == Terms("bounded", 30)
    assert rolling.rolling_of(before) == Rolling(28, True)
    body = _attest()
    out = _run(app.handle_knowledge_source_update(body))
    stored = _stored(fake)
    attestation = stored.kind_options["terms_attestation"]
    # The row keeps when and a digest of the reference, never its text.
    assert set(attestation) == {"at", "sha256"}
    assert attestation["sha256"] == sha256_text(REFERENCE)
    assert REFERENCE not in repr(stored.kind_options)
    assert kinds.ceiling_of(stored) == Terms("allowed")
    assert rolling.rolling_of(stored) is None
    assert out.kind_options is not None and out.kind_options.terms_attestation is None
    # The one record of the reference is the update's audit row.
    subject = app.source_update_audit_subject(body, out.model_dump())
    assert subject["terms_attestation"] == {
        "action": "recorded",
        "reference": REFERENCE,
        "sha256": sha256_text(REFERENCE),
    }
    assert "kind_options" not in subject
    for entry in (_listed(), _inspected()):
        assert entry.terms_attested_at == attestation["at"]
        assert entry.kind_options.terms_attestation is None


@pytest.mark.parametrize("auth", [NS_ADMIN, SCOPED_ORG_ADMIN], ids=["ns admin", "scoped"])
def test_an_attestation_takes_an_org_admin_s_own_token(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None, auth: AuthInfo
) -> None:
    """Fails when a namespace admin, or an org admin acting through a token scoped to the
    namespace, lifts the terms for every reader of the source."""
    src = _added(fake)
    detail = _refusal(app.handle_knowledge_source_update(_attest()), auth)
    assert (detail["code"], detail["reason"]) == ("AUTH_INSUFFICIENT", "org_admin_required")
    assert "an org admin who administers the namespace" in detail["message"]
    assert _stored(fake) == src
    # A window within the limit is a namespace admin's to set.
    _run(app.handle_knowledge_source_update(_update(rolling_days=10)), auth)
    assert _stored(fake).kind_options == {"rolling_days": 10}


@pytest.mark.parametrize("auth", [NS_ADMIN, ORG_ADMIN], ids=["ns admin", "org admin"])
def test_a_kind_that_takes_no_attestation_refuses_the_key_as_unknown(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None, auth: AuthInfo
) -> None:
    config = {"page_ids": ["0123456789abcdef0123456789abcdef"]}
    src = _added(fake, kind="notion", config=config, collection_wide_ack=ACK)
    detail = _refusal(app.handle_knowledge_source_update(_attest()), auth)
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "kind_options")
    assert "not an option of a notion source" in detail["message"]
    assert _stored(fake) == src
    with pytest.raises(LoomServerError, match="not an option of a slack source") as e:
        kinds.parse_kind_options("slack", {"terms_attestation": {"at": ""}}, prior={})
    assert e.value.to_detail()["reason"] == "kind_options"


def test_a_connected_drive_source_and_an_add_refuse_the_key(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None
) -> None:
    src = _added(fake)
    connected = dataclasses.replace(src, credential_mode="connected", owner_subject="person")
    fake.rows[(ORG, NS, NAME)] = connected
    detail = _refusal(app.handle_knowledge_source_update(_attest()))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "kind_options")
    assert _stored(fake) == connected
    # An attestation is recorded on a source once it is added: the add's probe and its
    # first turn run under the limit.
    body = _add(name="other-decks", kind_options={"terms_attestation": {"reference": REFERENCE}})
    detail = _refusal(app.handle_knowledge_source_add(body))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "kind_options")
    assert "once it is added" in detail["message"]
    assert (ORG, NS, "other-decks") not in fake.rows


def test_the_wire_model_bounds_the_reference() -> None:
    _attest("x" * 500)
    with pytest.raises(WireError):
        _attest("x" * 501)
    with pytest.raises(WireError):
        _update(terms_attestation={"reference": REFERENCE, "at": "2026-01-01"})


def test_a_withdrawal_brings_the_limit_back(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None
) -> None:
    _added(fake)
    _run(app.handle_knowledge_source_update(_attest()))
    body = _attest("")
    out = _run(app.handle_knowledge_source_update(body))
    assert "terms_attestation" not in _stored(fake).kind_options
    assert rolling.rolling_of(_stored(fake)) == Rolling(28, True)
    assert app.source_update_audit_subject(body, out.model_dump())["terms_attestation"] == {
        "action": "withdrawn",
        "reference": "",
        "sha256": "",
    }
    assert _listed().terms_attested_at == ""
    window = _listed().kind_options
    assert (window.rolling_days, window.rolling_rederive) == (28, True)


def test_an_attested_source_with_no_window_answers_none(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None
) -> None:
    """Fails when a source the attestation leaves with no window answers the window's
    defaults, which a client reads as the 28-day window it no longer keeps, or when one
    that sets its own window answers none."""
    _added(fake)
    out = _run(app.handle_knowledge_source_update(_attest()))
    for entry in (out, _listed(), _inspected()):
        options = entry.kind_options
        assert (options.rolling_days, options.rolling_rederive) == (None, None)
        assert options.include_comments is False
    out = _run(app.handle_knowledge_source_update(_update(rolling_days=60)))
    assert rolling.rolling_of(_stored(fake)) == Rolling(60, True)
    for entry in (out, _listed(), _inspected()):
        assert (entry.kind_options.rolling_days, entry.kind_options.rolling_rederive) == (60, True)


def test_a_withdrawal_that_leaves_a_window_past_the_limit_is_refused(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None
) -> None:
    """Fails when a withdrawal leaves a source keeping copies past its terms' limit, or
    when one that lowers the window in the same call is refused."""
    _added(fake)
    _run(app.handle_knowledge_source_update(_attest(rolling_days=60)))
    assert rolling.rolling_of(_stored(fake)) == Rolling(60, True)
    attested = _stored(fake)
    detail = _refusal(app.handle_knowledge_source_update(_attest("")))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "kind_options")
    assert "past this source's 30-day limit" in detail["message"]
    assert "set it to 30 or less in the same call" in detail["message"]
    assert _stored(fake) == attested
    _run(app.handle_knowledge_source_update(_attest("", rolling_days=30)))
    assert rolling.rolling_of(_stored(fake)) == Rolling(30, True)
    assert "terms_attestation" not in _stored(fake).kind_options


def test_mining_is_judged_on_the_options_the_update_leaves(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None
) -> None:
    """Fails when turning mining on beside the attestation that lifts the window is gated
    or stamped as for a rolling source, when one beside a withdrawal is not, when a
    withdrawal alone leaves the source mined with no stamp to purge its decisions by, or
    when an attestation keeps the stamp of a source it leaves without a window: a later
    withdrawal would mine it with no fresh act."""
    _added(fake)
    _run(app.handle_knowledge_source_update(_mined(REFERENCE)))
    attested = _stored(fake)
    assert (attested.mine_decisions, attested.mining_enabled_at) == (True, "")
    assert rolling.rolling_of(attested) is None and is_mined(attested)
    assert ROLLING_MINING_MIGRATION not in fleet["asked"]
    # A withdrawal alone leaves the switch on, but a rolling source with no stamp is not
    # mined.
    _run(app.handle_knowledge_source_update(_attest("")))
    assert _stored(fake).mine_decisions is True and not is_mined(_stored(fake))
    _run(app.handle_knowledge_source_update(_mined(REFERENCE)))
    attested = _stored(fake)
    # Mining turned on beside a withdrawal waits for every live process, then stamps it.
    detail = _refusal(app.handle_knowledge_source_update(_mined("")))
    assert (detail["code"], detail["reason"]) == ("OVERLOADED", "rollout_incomplete")
    assert _stored(fake) == attested
    fleet["at"] = ROLLING_MINING_MIGRATION
    _run(app.handle_knowledge_source_update(_mined("")))
    assert rolling.rolling_of(_stored(fake)) is not None
    assert is_mined(_stored(fake)) and _stored(fake).mining_enabled_at
    assert _listed().mine_decisions
    # An attestation alone lifts the window and drops the stamp: the source mines as any.
    _run(app.handle_knowledge_source_update(_attest()))
    assert _stored(fake).mining_enabled_at == "" and is_mined(_stored(fake))
    assert _listed().mine_decisions and _inspected().mine_decisions
    _run(app.handle_knowledge_source_update(_attest("")))
    assert _stored(fake).mine_decisions is True and not is_mined(_stored(fake))
    assert not _listed().mine_decisions and not _inspected().mine_decisions


def test_an_attestation_waits_for_every_replica_and_writes_nothing(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None
) -> None:
    """Fails when an attestation is written while a replica of an older build may run,
    whose card keeps the kind's 30-day limit over an attested source and would show and
    decide by the mode the attestation lifted."""
    src = _added(fake)
    fleet["at"] = TERMS_ATTESTATION_MIGRATION - 1
    detail = _refusal(app.handle_knowledge_source_update(_attest()))
    assert (detail["code"], detail["reason"]) == ("OVERLOADED", "rollout_incomplete")
    assert TERMS_ATTESTATION_MIGRATION in fleet["asked"]
    assert _stored(fake) == src


def test_a_worker_fed_entry_purges_on_removal_under_terms_that_bound_its_copies() -> None:
    """Fails when list and inspect read a source a worker feeds as unbounded for want of
    its terms: its card's terms bound its copies, so its removal purges them."""
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="threads",
        kind="mcp",
        source_id="s-1",
        credential_mode="worker",
        worker_subject="sa:mail",
    )
    bounded = Terms("bounded", 7)
    window = app.windows_shown([src], {}, {"threads": CardContract(terms=bounded)})["threads"]
    assert window == rolling.worker_window(bounded)
    assert app._terms_shown(src, window, shown=False, purge=True)["removal_purges"]
    # No card: the terms are unstated, and nothing bounds the copies.
    unbounded = app.windows_shown([src], {}, {})["threads"]
    assert unbounded is None
    assert not app._terms_shown(src, unbounded, shown=False, purge=True)["removal_purges"]


def test_an_entry_says_whether_a_removal_purges_its_copies(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None
) -> None:
    _added(fake)
    assert _listed().removal_purges and _inspected().removal_purges
    # Not until every replica finishes such a purge.
    fleet["at"] = TERMS_ATTESTATION_MIGRATION - 1
    assert not _listed().removal_purges and not _inspected().removal_purges
    fleet["at"] = TERMS_ATTESTATION_MIGRATION
    # An attested source that sets no window keeps its copies as any source.
    _run(app.handle_knowledge_source_update(_attest()))
    assert not _listed().removal_purges and not _inspected().removal_purges


def test_a_list_reads_the_fleet_once_and_only_for_a_rolling_source(
    fake: _Store, fleet: dict[str, Any], no_grant_reads: None
) -> None:
    """Fails when a list reads the fleet for each rolling source it lists, a read each on
    the request path while the fleet cannot be read (the cache keeps no such answer), or
    reads it with no rolling source listed."""
    _added(fake)
    _added(fake, name="design-decks-2")
    listed = KnowledgeSourceListInput(org=ORG, namespace=NS)
    out = _run(app.handle_knowledge_source_list(listed))
    assert [e.removal_purges for e in out.sources] == [True, True]
    assert fleet["cached"].count(TERMS_ATTESTATION_MIGRATION) == 1
    for name in (NAME, "design-decks-2"):
        attest = _attest().model_copy(update={"name": name})
        _run(app.handle_knowledge_source_update(attest))
    fleet["cached"].clear()
    _run(app.handle_knowledge_source_list(listed))
    assert TERMS_ATTESTATION_MIGRATION not in fleet["cached"]
