"""The permission path a shared page store add names (server/knowledge/app/source_paths.py):
an add that sends neither `collection_wide_ack` nor another offered `access` is refused
422 `permission_path_missing` before its probe, naming the offers its dry run answers, in
the words the CLI and the dashboard show (`sdk/testdata/refusals/permission_path_missing.json`).

A defect these fail on: a pathless add stored collection-wide with no acknowledgement,
refused after its probe drew on the upstream, refused on its dry run, which answers the
hash it needs, or naming observed access before the kind proved person listing or while
the deployment cannot serve it; a refusal that does not say why observed access is
missing; a sent `access` refused as pathless rather than by its own check; a connected
source refused; and an update checked, which takes no `access`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import machines
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import (
    collection_wide_ack,
    conformance,
    connected_sources,
    mirror_readiness,
    source_paths,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import native_proof
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import Exposure
from server.knowledge.domain.native_proof import NativePersonListing
from server.settings import settings
from tests.unit.connected_account_fake import checked
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads((ROOT / "sdk/testdata/refusals/permission_path_missing.json").read_text())
CASES: dict[str, dict[str, Any]] = FIXTURE["cases"]
PAGE = "0123456789abcdef0123456789abcdef"
HASH = "c" * 64
KEY = (ORG, NS, "wiki")
PROVEN = NativePersonListing(True, "", False)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Per-item paths served, every live process at every migration and the page store's
    exposure read from no upstream; `serving` turns the per-item paths off."""
    state: dict[str, Any] = {"serving": True}

    async def _serving() -> bool:
        return bool(state["serving"])

    async def _fleet_at(ch: Any, migration: int) -> bool:
        return True

    async def _exposure(src: Any, *, credential: str = "", adding: bool) -> Exposure:
        return Exposure((), more_roots=0, other=0, counted=0, complete=True, roots_digest="")

    monkeypatch.setattr(mirror_readiness, "serving", _serving)
    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(collection_wide_ack, "exposure_of", _exposure)
    return state


def _verdict(monkeypatch: pytest.MonkeyPatch, listing: NativePersonListing | None) -> None:
    """The page store's committed live verdict on `person_listing`, as a release ships it:
    the offers read it from the proof module, the observed add from conformance."""
    held = MappingProxyType({} if listing is None else {"notion": listing})
    monkeypatch.setattr(native_proof, "NATIVE_PERSON_LISTING", held)
    monkeypatch.setattr(conformance, "NATIVE_PERSON_LISTING", held)


def _wiki(**kw: Any) -> Any:
    return _add(
        name="wiki",
        kind="notion",
        config=None,
        items=[{"type": "page", "id": PAGE}],
        credential="ntn_unit-test-key",
        **kw,
    )


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value.to_detail()


@pytest.mark.parametrize(
    ("listing", "serving", "case"),
    [
        (PROVEN, True, "observed_offered"),
        (PROVEN, False, "observed_waiting"),
        (None, True, "observed_unproven"),
        (
            NativePersonListing(False, "failed:revocation:still_listed", None),
            True,
            "observed_unproven",
        ),
    ],
    ids=["proven", "per-item-paths-off", "no-verdict", "failed-verdict"],
)
@pytest.mark.parametrize("access", [None, "namespace"])
def test_an_add_naming_no_path_is_refused_before_its_probe_with_the_offers(
    fake: _Store,
    world: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    listing: NativePersonListing | None,
    serving: bool,
    case: str,
    access: str | None,
) -> None:
    _verdict(monkeypatch, listing)
    world["serving"] = serving
    refused = _refusal(app.handle_knowledge_source_add(_wiki(access=access)))
    assert (refused["code"], refused["reason"]) == ("VALIDATION_FAILED", "permission_path_missing")
    assert refused["paths"] == CASES[case]["paths"]
    assert refused["message"] == CASES[case]["message"]
    assert fake.rows == {} and fake.probes == []


def test_the_dry_run_answers_the_offers_and_the_hash_and_is_never_refused(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _verdict(monkeypatch, PROVEN)
    out = asyncio.run(app.handle_knowledge_source_add(_wiki(dry_run=True)))
    assert out.paths is not None
    assert [p.model_dump() for p in out.paths] == CASES["observed_offered"]["paths"]
    assert out.ack_hash and out.reader_count == 0 and out.exposure is not None
    assert fake.rows == {}


def test_an_add_with_the_acknowledgement_names_its_path(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that is no person's act over HTTP stores the source due, as any registration
    of one does; the path is named all the same."""
    _verdict(monkeypatch, None)
    asyncio.run(app.handle_knowledge_source_add(_wiki(collection_wide_ack=HASH)))
    src = fake.rows[KEY]
    assert src.access == domain.NAMESPACE_ACCESS and src.ack_due_at


def test_an_add_sent_observed_is_stored_observed_once_the_kind_proves_listing(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _verdict(monkeypatch, PROVEN)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(mirror_readiness, "serving_now", lambda: True)
    asyncio.run(app.handle_knowledge_source_add(_wiki(access="observed")))
    src = fake.rows[KEY]
    assert src.access == domain.OBSERVED_ACCESS and not src.ack_due_at


def test_a_sent_access_is_left_to_its_own_check(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Observed access on a kind that has not proved person listing, and per-item access
    on a kind that keeps no item's permission list, are refused for what they lack."""
    _verdict(monkeypatch, None)
    for access in ("observed", "mirrored"):
        refused = _refusal(app.handle_knowledge_source_add(_wiki(access=access)))
        assert refused["reason"] == "capability_missing", refused
    assert fake.rows == {} and fake.probes == []


def _never_checked(monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    """`source_paths.require_path` fails the case when `what` calls it."""

    async def _checked(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"{what} checked a permission path")

    monkeypatch.setattr(source_paths, "require_path", _checked)


def test_a_connected_add_is_stored_with_no_path(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's own account reads the source for them alone: its add names no path and
    is never checked for one."""
    _never_checked(monkeypatch, "a connected add")

    @contextlib.asynccontextmanager
    async def _lease(*args: Any, **kwargs: Any) -> AsyncIterator[None]:
        yield

    accounts = connected_sources.accounts
    monkeypatch.setattr(connected_sources.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(connected_sources, "source_store", fake)
    monkeypatch.setattr(accounts, "client", lambda kind: None)
    monkeypatch.setattr(accounts, "own_subject", AsyncMock(return_value=(ORG, "ana")))
    monkeypatch.setattr(accounts, "account_lease", _lease)
    monkeypatch.setattr(accounts, "checked_for", AsyncMock(return_value=checked("notion")))
    account = SimpleNamespace(connection_id="conn-ana")
    monkeypatch.setattr(connected_sources.account_store, "get", AsyncMock(return_value=account))
    page = {"type": "page", "id": PAGE}
    added = _add(
        name="wiki",
        kind="notion",
        config=None,
        items=[page],
        credential="",
        credential_mode="connected",
    )
    asyncio.run(app.handle_knowledge_source_add(added))
    src = fake.rows[KEY]
    assert (src.credential_mode, src.access, src.owner_subject) == ("connected", "mirrored", "ana")
    assert (src.collection_wide_ack, src.ack_due_at) == ({}, "")


def test_a_kind_that_states_no_paths_is_not_checked(fake: _Store, world: dict[str, Any]) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    assert fake.rows[(ORG, NS, "design-decks")].access == domain.NAMESPACE_ACCESS


def test_an_update_never_checks_a_path(
    fake: _Store, world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An update takes no `access`, and an acknowledgement it sends names its path: a
    person's acknowledgement with the hash its dry run answers is stored, and so is a
    change of anything else."""
    asyncio.run(app.handle_knowledge_source_add(_wiki(collection_wide_ack=HASH)))
    assert fake.rows[KEY].ack_due_at  # no person's acknowledgement: stored due
    _never_checked(monkeypatch, "an update")
    rules = collection_wide_ack.document_rules
    monkeypatch.setattr(rules, "person_over_http", lambda **_: True)
    monkeypatch.setattr(rules, "require_person", lambda *args, **kwargs: None)
    monkeypatch.setattr(collection_wide_ack, "_write", fake.insert_source)
    named = {"org": ORG, "namespace": NS, "name": "wiki"}

    def update(**change: Any) -> Any:
        sent = KnowledgeSourceUpdateInput(**named, **change)
        return asyncio.run(app.handle_knowledge_source_update(sent))

    shown = update(dry_run=True)
    assert shown.ack_hash
    update(collection_wide_ack=shown.ack_hash)
    src = fake.rows[KEY]
    assert src.collection_wide_ack["preview_sha256"] == shown.ack_hash and not src.ack_due_at
    update(paused=True)
    assert fake.rows[KEY].paused
