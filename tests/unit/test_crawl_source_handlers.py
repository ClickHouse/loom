"""Crawl source handlers: remove and sync_now ask the operator check before and under the
sources lease, a removed or retired crawl row keeps no selection, approval or registrant,
a listing shows crawl options only to an operator, a provider outage answers retryably,
a refused authority check answers as a refused credential and one made after a failed
read retryably, an update proves the operator before it compares items, an add stores
`discover_org_wide` and its tier beside its selectors, a malformed add, or an operator's
malformed update, is a bad config, the mining switch named alone registers nothing again,
a check names an API the upstream turned off and releases no source held for it, an add,
rotate or update refuses that API as such, and an approved key is stored sealed under the
sealing root."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from server.auth import authz, source_registration
from server.auth.fail_closed import marks_unverified, note_unreadable
from server.clients import _vendor
from server.core import environment_tier, request_work
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    ValidationError,
    classified,
)
from server.core.secrets_at_rest import unseal
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceCheckInput,
    KnowledgeSourceCrawlOptions,
    KnowledgeSourceListInput,
    KnowledgeSourceRemoveInput,
    KnowledgeSourceSyncNowInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import crawl_sources, item_links_write, source_push, sources
from server.knowledge.domain.sources import (
    DISABLED_ACTION,
    REMOVAL_MARK,
    KnowledgeSource,
    removal_mark,
)
from server.knowledge.store import sources as source_store
from server.knowledge.store.source_retirements import Retirement

_SOURCE = KnowledgeSource(
    org="org",
    namespace="team",
    name="workspace",
    kind="gdrive",
    source_id="a8895a80-d41c-4515-8c89-57fc1f7b4994",
    config={},
    credential_mode="crawl",
    access="mirrored",
    items=[{"type": "folder", "id": "folder-identifier"}],
    crawl_options={
        "directory_subject": "directory@example.com",
        "subjects": [{"type": "group", "email": "team@example.com"}],
    },
    approval_enc="sealed-approval",
    registrant_subject="admin@example.com",
)


@pytest.fixture
def in_request() -> Iterator[None]:
    """A request's work bag, as a served call has one."""
    marker = request_work._current.set(None)
    request_work.begin()
    yield
    request_work._current.reset(marker)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    seen: dict[str, list[Any]] = {"operator": [], "inserted": [], "state": []}

    @contextlib.asynccontextmanager
    async def lease(*_a: Any, **_k: Any) -> AsyncIterator[None]:
        yield

    async def source(*_a: Any) -> KnowledgeSource:
        return _SOURCE

    async def operator(src: KnowledgeSource) -> None:
        seen["operator"].append(src.name)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def queued(src: KnowledgeSource, **_: Any) -> Retirement:
        return Retirement(src.org, src.namespace, src.name, src.source_id, src.kind, "mirror")

    async def state(_src: KnowledgeSource) -> dict[str, str]:
        return {}

    async def update(_src: KnowledgeSource, _state: Any, change: dict[str, Any]) -> None:
        seen["state"].append(change)

    async def insert(src: KnowledgeSource) -> None:
        seen["inserted"].append(src)

    monkeypatch.setattr(sources, "sources_lease", lease)
    monkeypatch.setattr(sources.store, "get_source", source)
    monkeypatch.setattr(sources.store, "insert_source", insert)
    monkeypatch.setattr(sources, "_queue_removal", queued)
    monkeypatch.setattr(sources, "_require_source_namespace", nothing)
    monkeypatch.setattr(sources, "_read_state", state)
    monkeypatch.setattr(sources, "_update_state", update)
    monkeypatch.setattr(source_push, "retire", nothing)
    monkeypatch.setattr(crawl_sources, "require_operator", operator)
    return seen


_REMOVE = KnowledgeSourceRemoveInput(
    org="org", namespace="team", name="workspace", confirm="workspace"
)


@pytest.fixture
def removal(world: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A removal's steps, each tagged with the `version` of the row it acted on: the
    source reads as `_SOURCE` (0) before the lease and as a fresh row (1) after it, and
    the operator check, both link retractions and the lease record themselves."""
    fresh = dataclasses.replace(_SOURCE, version=1)
    reads = iter([_SOURCE])
    steps: list[str] = []

    async def source(*_a: Any) -> KnowledgeSource:
        return next(reads, fresh)

    async def operator(src: KnowledgeSource) -> None:
        steps.append(f"operator {src.version}")

    async def retract(src: KnowledgeSource) -> int:
        steps.append(f"retract {src.version}")
        return 0

    async def late(src: KnowledgeSource, *, share: float) -> int:
        steps.append(f"late {src.version}")
        return 0

    @contextlib.asynccontextmanager
    async def lease(*_a: Any, **_k: Any) -> AsyncIterator[None]:
        steps.append("lease")
        yield

    monkeypatch.setattr(sources.store, "get_source", source)
    monkeypatch.setattr(crawl_sources, "require_operator", operator)
    monkeypatch.setattr(item_links_write, "retract_source", retract)
    monkeypatch.setattr(item_links_write, "retract_late", late)
    monkeypatch.setattr(sources, "sources_lease", lease)
    return steps


@pytest.mark.asyncio
async def test_remove_checks_the_operator_before_and_under_the_lease_and_clears_the_crawl_selection(
    world: dict[str, list[Any]], removal: list[str]
) -> None:
    """The operator check passes on the row read before the links are retracted, and again
    on the row read under the lease, which is the row the removal retires."""
    await sources.handle_knowledge_source_remove(_REMOVE)
    assert removal == ["operator 0", "retract 0", "lease", "operator 1", "late 1"]
    (retired,) = world["inserted"]
    assert retired.version == 1
    assert not retired.active and retired.pending_delete
    assert (retired.crawl_options, retired.approval_enc, retired.registrant_subject) == ({}, "", "")
    assert (retired.credential_enc, retired.secret_enc) == ("", "")


@pytest.mark.asyncio
async def test_a_removal_marks_the_retired_source_for_the_link_repair(
    world: dict[str, list[Any]], removal: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a removal writes the mark the governance pass's link repair reads, naming the
    source it retired and when, once that source's row is retired."""
    monkeypatch.setattr(sources, "naive_utc_now_ms", lambda: datetime(2026, 3, 4, 5, 6, 7, 8000))
    await sources.handle_knowledge_source_remove(_REMOVE)
    (mark,) = [change[REMOVAL_MARK] for change in world["state"] if REMOVAL_MARK in change]
    assert mark["source_id"] == _SOURCE.source_id
    read = removal_mark(mark, _SOURCE.source_id)
    assert read is not None and read.at == datetime(2026, 3, 4, 5, 6, 7, 8000, tzinfo=UTC)
    assert not read.done  # the repair has yet to find the source holding nothing
    assert removal_mark(mark, "another source") is None


@pytest.mark.asyncio
async def test_remove_refused_on_the_row_read_under_the_lease_retires_nothing(
    world: dict[str, list[Any]], removal: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator check that passes on the row read before the lease and refuses the row
    read under it refuses the removal, after the links are retracted and before anything
    is retired."""

    async def operator(src: KnowledgeSource) -> None:
        removal.append(f"operator {src.version}")
        if src.version == 1:
            raise crawl_sources.unavailable()

    monkeypatch.setattr(crawl_sources, "require_operator", operator)
    with pytest.raises(ValidationError) as caught:
        await sources.handle_knowledge_source_remove(_REMOVE)
    assert caught.value.to_detail()["code"] == "CREDENTIAL_REFUSED"
    assert world["inserted"] == []
    assert removal == ["operator 0", "retract 0", "lease", "operator 1"]


@pytest.mark.asyncio
async def test_sync_now_checks_the_operator_before_and_under_the_lease(
    world: dict[str, list[Any]],
) -> None:
    await sources.handle_knowledge_source_sync_now(
        KnowledgeSourceSyncNowInput(org="org", namespace="team", name="workspace")
    )
    assert world["operator"] == ["workspace", "workspace"]
    assert len(world["state"]) == 1


@pytest.mark.asyncio
async def test_a_refused_operator_records_no_sync_request(
    world: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(_src: KnowledgeSource) -> None:
        raise crawl_sources.unavailable()

    monkeypatch.setattr(crawl_sources, "require_operator", refused)
    with pytest.raises(ValidationError) as caught:
        await sources.handle_knowledge_source_sync_now(
            KnowledgeSourceSyncNowInput(org="org", namespace="team", name="workspace")
        )
    assert caught.value.to_detail()["code"] == "CREDENTIAL_REFUSED"
    assert not world["state"]


@pytest.mark.asyncio
async def test_namespace_retirement_clears_the_crawl_selection(
    world: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def listed(*_a: Any) -> list[KnowledgeSource]:
        return [_SOURCE]

    monkeypatch.setattr(sources.store, "list_sources", listed)
    assert await sources.deactivate_namespace_sources("org", "team") == ["workspace"]
    (retired,) = world["inserted"]
    assert not retired.active and retired.pending_delete
    assert (retired.crawl_options, retired.approval_enc, retired.registrant_subject) == ({}, "", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", [True, False])
async def test_a_listing_shows_crawl_options_only_to_an_operator_from_cached_grants(
    in_request: None, world: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, operator: bool
) -> None:
    asked: list[bool] = []

    async def checked(_src: KnowledgeSource, *, fresh: bool = True) -> None:
        asked.append(fresh)
        if not operator:
            raise crawl_sources.unavailable()

    async def listed(*_a: Any) -> list[KnowledgeSource]:
        return [_SOURCE]

    async def states(*_a: Any) -> dict[str, Any]:
        return {}

    async def nothing_refused(*_a: Any) -> None:
        return None

    monkeypatch.setattr(crawl_sources, "require_operator", checked)
    monkeypatch.setattr(sources.store, "list_sources", listed)
    monkeypatch.setattr(sources.store, "read_states", states)
    monkeypatch.setattr(sources, "place_refusal", nothing_refused)
    out = await sources.handle_knowledge_source_list(
        KnowledgeSourceListInput(org="org", namespace="team")
    )
    (entry,) = out.sources
    assert asked == [False]
    assert entry.crawl_options == (_SOURCE.crawl_options if operator else {})
    # A crawl source is nobody's own, and its details are an operator's alone.
    assert entry.owned_by_caller is False
    assert entry.items == (_SOURCE.items if operator else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", [True, False])
async def test_inspect_shows_a_crawl_source_and_its_documents_only_to_an_operator(
    in_request: None,
    world: dict[str, list[Any]],
    monkeypatch: pytest.MonkeyPatch,
    operator: bool,
) -> None:
    from types import SimpleNamespace

    from server.knowledge.api.models_sources import KnowledgeSourceInspectInput

    async def checked(_src: KnowledgeSource, *, fresh: bool = True) -> None:
        if not operator:
            raise crawl_sources.unavailable()

    async def plan(*_a: Any) -> Any:
        return SimpleNamespace(marked=False)

    async def states(*_a: Any) -> dict[str, Any]:
        return {}

    collected: list[str] = []

    async def titles(*_a: Any, **_k: Any) -> list[Any]:
        collected.append("titles")
        return []

    monkeypatch.setattr(crawl_sources, "require_operator", checked)
    monkeypatch.setattr(sources.source_access, "prepare", plan)
    monkeypatch.setattr(sources.store, "read_states", states)
    monkeypatch.setattr(sources.source_titles, "collect", titles)
    out = await sources.handle_knowledge_source_inspect(
        KnowledgeSourceInspectInput(org="org", namespace="team", name="workspace")
    )
    assert out.owned_by_caller is False
    assert out.crawl_options == (_SOURCE.crawl_options if operator else {})
    assert out.items == (_SOURCE.items if operator else [])
    # Only an operator's inspect reads the source's document titles.
    assert collected == (["titles"] if operator else []) and out.documents == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raised", "retryable"),
    [
        ("unreachable", True),
        ("rate-limited", True),
        ("server-error", True),
        ("timeout", True),
        ("refused", False),
        ("invalid", False),
    ],
)
async def test_a_provider_outage_answers_retryably_and_a_refusal_does_not(
    in_request: None, raised: str, retryable: bool
) -> None:
    errors: dict[str, Exception] = {
        "unreachable": _vendor.Unreachable("delegated read unavailable"),
        "rate-limited": _vendor.RateLimited("delegated read", status=429),
        "server-error": _vendor.VendorError("delegated read: http_503", status=503),
        "timeout": TimeoutError(),
        "refused": _vendor.CredentialRefused("delegated read refused", status=400),
        "invalid": _vendor.VendorError("invalid directory response"),
    }
    with pytest.raises(BackendUnavailableError if retryable else ValidationError) as caught:
        async with crawl_sources.private():
            raise errors[raised]
    if not retryable:
        assert caught.value.to_detail()["code"] == "CREDENTIAL_REFUSED"


@marks_unverified
async def _role_law(*, unread: bool) -> None:
    """A role law that refuses, after a read it needed failed where `unread`."""
    if unread:
        note_unreadable()
    raise PermissionError("principal 'admin@example.com' cannot access 'org/team'")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "code", "retryable"),
    [
        ("registration", "CREDENTIAL_REFUSED", False),
        ("role-law", "CREDENTIAL_REFUSED", False),
        ("subject", "CREDENTIAL_REFUSED", False),
        ("role-law-unread", "BACKEND_UNAVAILABLE", True),
        ("coded", "AUTH_INSUFFICIENT", False),
    ],
)
async def test_a_refused_authority_check_answers_as_the_credential_and_an_unread_one_retryably(
    in_request: None, refusal: str, code: str, retryable: bool
) -> None:
    """Fails when a refusal of the permit's or the approval's check in a crawl op's
    private work (`source_registration.Refused`, the role law's PermissionError, a
    refused subject's `ActedForRefused`) answers other than CREDENTIAL_REFUSED, when the
    role law's refusal after a failed read (`fail_closed.marks_unverified`) answers other
    than a 503 BACKEND_UNAVAILABLE with a wait, of a class that is retryable, or when a
    coded refusal is not answered as raised. None names `retryable` itself: a
    registration's commit asks again after its writes, so the op decides."""

    async def _refuse() -> None:
        if refusal.startswith("role-law"):
            await _role_law(unread=refusal.endswith("unread"))
        raise {
            "registration": source_registration.Refused(),
            "subject": authz.ActedForRefused("subject revoked"),
            "coded": AuthInsufficientError("a coded refusal"),
        }[refusal]

    with pytest.raises(LoomServerError) as caught:
        async with crawl_sources.private():
            await _refuse()
    raised = caught.value.to_detail()
    assert "retryable" not in raised
    detail = classified(raised, caught.value.status_code)
    assert (detail["code"], detail["retryable"]) == (code, retryable)
    assert ("retry_after_s" in detail) == retryable


@pytest.mark.asyncio
@pytest.mark.parametrize("item", ["folder-identifier", "folder-unheld"])
async def test_a_non_operator_learns_nothing_of_the_items_from_an_update(
    in_request: None, monkeypatch: pytest.MonkeyPatch, item: str
) -> None:
    async def refused(*_a: Any) -> None:
        raise crawl_sources.unavailable()

    monkeypatch.setattr(crawl_sources, "_draft", refused)
    with pytest.raises(ValidationError) as caught:
        await crawl_sources.update(
            _SOURCE,
            KnowledgeSourceUpdateInput(
                org="org",
                namespace="team",
                name="workspace",
                remove_items=[{"type": "folder", "id": item}],
            ),
        )
    # A held and an unheld item answer alike, before the change is compared.
    assert caught.value.to_detail()["code"] == "CREDENTIAL_REFUSED"


def _crawl_options(*emails: str) -> KnowledgeSourceCrawlOptions:
    return KnowledgeSourceCrawlOptions(
        directory_subject="directory@example.com",
        subjects=[{"type": "person", "email": address} for address in emails],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [True, False])
async def test_every_source_answer_states_its_access_rule(
    in_request: None, world: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    from types import SimpleNamespace

    from server.knowledge.api.models_sources import KnowledgeSourceInspectInput

    operator = True
    committed: list[str] = []

    async def approved(source: KnowledgeSource, _credential: str, *, expected: Any) -> Any:
        return source, crawl_sources._Draft(source, None, None, deadline=0.0)

    async def commit(source: KnowledgeSource, _draft: Any) -> None:
        committed.append(source.name)

    async def checked(_src: KnowledgeSource, *, fresh: bool = True) -> None:
        if not operator:
            raise crawl_sources.unavailable()

    async def listed(*_a: Any) -> list[KnowledgeSource]:
        return [_SOURCE]

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return {}

    async def plan(*_a: Any) -> Any:
        return SimpleNamespace(marked=False)

    monkeypatch.setattr(type(sources.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(sources.settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(sources.settings, "jwt_secret", "unit-test-root-secret")
    monkeypatch.setattr(crawl_sources, "_approve", approved)
    monkeypatch.setattr(crawl_sources, "_commit", commit)
    monkeypatch.setattr(crawl_sources, "require_operator", checked)
    monkeypatch.setattr(sources.store, "list_sources", listed)
    monkeypatch.setattr(sources.store, "read_states", nothing)
    monkeypatch.setattr(sources, "place_refusal", nothing)
    monkeypatch.setattr(sources.source_access, "prepare", plan)
    monkeypatch.setattr(sources.source_titles, "collect", nothing)
    request = KnowledgeSourceAddInput(
        org="org",
        namespace="team",
        name="workspace",
        kind="gdrive",
        credential_mode="crawl",
        credential="key",
        crawl_options=_crawl_options("one@example.com"),
        dry_run=dry_run,
    )
    added = await crawl_sources.add(
        request,
        name="workspace",
        kind="gdrive",
        config={},
        items=_SOURCE.items,
        tier="",
        tier_override="",
    )
    assert committed == ([] if dry_run else ["workspace"])
    rule = {
        "reader_policy": "source_permission_checked",
        "reason": "",
        "stores_copy": True,
        "later_matches": True,  # a folder lists what is in it on each pass
        "limits": ["selected_groups_only", "link_shares_not_read"],
        "permission_lag_bound_s": None,
        "capped": False,
        "recheck_after_s": None,  # a crawl source takes no recheck age
        # A source read per item takes no acknowledgement.
        "acknowledged_at": None,
        "reader_count": None,
        "acknowledgement": None,
        "public_grant": False,
        "acknowledgement_due_at": None,
        "acknowledgement_needed": None,
        # Only a source assigned to a worker declares its upstream's rights.
        "upstream_rights": None,
        "upstream_rights_at": None,
        "upstream_rights_by": None,
    }
    assert added.access_rule is not None and added.access_rule.model_dump() == rule
    for operator in (True, False):
        (entry,) = (
            await sources.handle_knowledge_source_list(
                KnowledgeSourceListInput(org="org", namespace="team")
            )
        ).sources
        seen = await sources.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org="org", namespace="team", name="workspace")
        )
        for answer in (entry, seen):
            # What follows from the items goes only to the operator who is shown them.
            assert answer.items == (_SOURCE.items if operator else [])
            assert answer.access_rule is not None
            assert answer.access_rule.model_dump() == rule | {
                "later_matches": True if operator else None
            }
    # The switch that stops every crawl read is stated, with nothing else changed.
    monkeypatch.setattr(sources.settings, "knowledge_mirrored_sources_enabled", False)
    (entry,) = (
        await sources.handle_knowledge_source_list(
            KnowledgeSourceListInput(org="org", namespace="team")
        )
    ).sources
    assert entry.access_rule is not None
    assert entry.access_rule.model_dump(exclude_defaults=True) == {
        "reader_policy": "unavailable",
        "reason": "mirrored_sources_off",
        "stores_copy": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("on", [True, False])
async def test_an_add_stores_discover_org_wide_and_its_tier_beside_the_selectors(
    in_request: None, monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    """Fails when a crawl add drops `discover_org_wide` or the tier and override its
    admission gave it, or when the switch changes the selectors its approval covers, as
    the stored row reads back."""
    committed: list[KnowledgeSource] = []

    async def approve(source: KnowledgeSource, _credential: str, *, expected: Any) -> Any:
        return source, crawl_sources._Draft(source, None, None, deadline=0.0)

    async def commit(source: KnowledgeSource, _draft: Any) -> None:
        committed.append(source)

    monkeypatch.setattr(crawl_sources, "_approve", approve)
    monkeypatch.setattr(crawl_sources, "_commit", commit)
    monkeypatch.setattr(crawl_sources.source_gates, "require_fleet", AsyncMock())
    request = KnowledgeSourceAddInput(
        org="org",
        namespace="team",
        name="workspace",
        kind="gdrive",
        credential_mode="crawl",
        credential="key",
        crawl_options=_crawl_options("one@example.com"),
        discover_org_wide=on,
    )
    override = environment_tier.override_json(
        environment_tier.TierOverride(
            reason="r",
            by="human:ann",
            at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
            tier="staging",
            deployment_tier="production",
        )
    )
    await crawl_sources.add(
        request,
        name="workspace",
        kind="gdrive",
        config={},
        items=[],
        tier="staging",
        tier_override=override,
    )
    [saved] = committed
    stored = source_store._source(source_store._row(saved, source_store._raw_columns(saved)))
    assert stored.discover_org_wide is on
    assert (stored.tier, stored.tier_override) == ("staging", override)
    assert stored.crawl_options == {
        "directory_subject": "directory@example.com",
        "subjects": [{"type": "person", "email": "one@example.com"}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("dry_run", [False, True])
async def test_an_add_refreshes_the_catalogue_index_of_its_namespace(
    in_request: None, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Fails when a crawl add leaves its card out of `loom_search` until the governance
    worker's next pass, or when a dry run, which registers nothing, starts a refresh."""
    committed: list[KnowledgeSource] = []
    started: list[KnowledgeSource] = []

    async def approve(source: KnowledgeSource, _credential: str, *, expected: Any) -> Any:
        return source, crawl_sources._Draft(source, None, None, deadline=0.0)

    async def commit(source: KnowledgeSource, _draft: Any) -> None:
        committed.append(source)

    monkeypatch.setattr(crawl_sources, "_approve", approve)
    monkeypatch.setattr(crawl_sources, "_commit", commit)
    monkeypatch.setattr(crawl_sources.source_gates, "require_fleet", AsyncMock())
    monkeypatch.setattr(crawl_sources.catalog_admin, "start_index", started.append)
    request = KnowledgeSourceAddInput(
        org="org",
        namespace="team",
        name="workspace",
        kind="gdrive",
        credential_mode="crawl",
        credential="key",
        crawl_options=_crawl_options("one@example.com"),
        dry_run=dry_run,
    )
    await crawl_sources.add(
        request, name="workspace", kind="gdrive", config={}, items=[], tier="", tier_override=""
    )
    assert started == committed
    assert len(committed) == (0 if dry_run else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "options", "credential", "code"),
    [
        ("notion", _crawl_options("one@example.com"), "key", "BAD_CONFIG"),
        ("gdrive", None, "key", "BAD_CONFIG"),
        ("gdrive", _crawl_options("one@example.com"), "", "CREDENTIAL_REFUSED"),
        ("gdrive", _crawl_options("not-an-address"), "key", "BAD_CONFIG"),
        ("gdrive", _crawl_options("one@example.com", "One@Example.com"), "key", "BAD_CONFIG"),
    ],
)
async def test_a_malformed_crawl_add_is_a_bad_config_and_a_missing_key_is_refused(
    in_request: None, kind: str, options: Any, credential: str, code: str
) -> None:
    request = KnowledgeSourceAddInput.model_construct(
        org="org", namespace="team", credential=credential, crawl_options=options
    )
    with pytest.raises(ValidationError) as caught:
        await crawl_sources.add(
            request, name="workspace", kind=kind, config={}, items=[], tier="", tier_override=""
        )
    assert caught.value.to_detail()["code"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", [False, True])
async def test_malformed_update_options_are_judged_only_for_an_operator(
    in_request: None, monkeypatch: pytest.MonkeyPatch, operator: bool
) -> None:
    async def draft(*_a: Any) -> None:
        if not operator:
            raise crawl_sources.unavailable()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    def opened(*_a: Any) -> str:
        raise AssertionError("the credential opened for a refused change")

    monkeypatch.setattr(crawl_sources, "_draft", draft)
    monkeypatch.setattr(crawl_sources.crawl_authority, "validate_indexed", nothing)
    monkeypatch.setattr(crawl_sources.crawl_authority, "open_credential", opened)
    with pytest.raises(ValidationError) as caught:
        await crawl_sources.update(
            _SOURCE,
            KnowledgeSourceUpdateInput(
                org="org",
                namespace="team",
                name="workspace",
                crawl_options=_crawl_options("not-an-address"),
            ),
        )
    detail = caught.value.to_detail()
    assert detail["code"] == ("BAD_CONFIG" if operator else "CREDENTIAL_REFUSED")
    assert ("crawl_options" in detail["message"]) is operator


@pytest.mark.asyncio
@pytest.mark.parametrize("operator", [False, True])
async def test_the_mining_switch_alone_does_not_register_a_crawl_source_again(
    in_request: None, world: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, operator: bool
) -> None:
    """A crawl source is never mined, so the switch is no change to it. The update would
    renew the registration, dropping the approval and the sync state, for nothing."""

    async def draft(*_a: Any) -> None:
        if not operator:
            raise crawl_sources.unavailable()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    def opened(*_a: Any) -> str:
        raise AssertionError("the credential opened for a switch that changes nothing")

    states: list[Any] = []

    async def write_state(*args: Any, **_k: Any) -> None:
        states.append(args)

    monkeypatch.setattr(crawl_sources.store, "write_state", write_state)
    monkeypatch.setattr(crawl_sources, "_draft", draft)
    monkeypatch.setattr(crawl_sources.crawl_authority, "validate_indexed", nothing)
    monkeypatch.setattr(crawl_sources.crawl_authority, "open_credential", opened)
    with pytest.raises(ValidationError) as caught:
        await sources.handle_knowledge_source_update(
            KnowledgeSourceUpdateInput(
                org="org", namespace="team", name="workspace", mine_decisions=False
            )
        )
    detail = caught.value.to_detail()
    # The operator is proven first: a caller who is not one learns nothing of the source.
    assert detail["code"] == ("BAD_CONFIG" if operator else "CREDENTIAL_REFUSED")
    assert ("crawl_options" in detail["message"]) is operator
    assert world["inserted"] == [] and states == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("bind_host", "creator"), [("127.0.0.1", "you"), ("0.0.0.0", "")])
async def test_the_local_single_user_is_the_crawl_sources_creator(
    in_request: None, monkeypatch: pytest.MonkeyPatch, bind_host: str, creator: str
) -> None:
    """Fails when a crawl source added without a token on a single-user server only this
    machine reaches records no creator, or records `you` on any other server."""
    from server.auth.context import set_current_auth
    from tests.unit.single_user import serve

    approved: list[KnowledgeSource] = []

    async def approve(source: KnowledgeSource, _credential: str, *, expected: Any) -> Any:
        approved.append(source)
        return source, crawl_sources._Draft(source, None, None, deadline=0.0)

    async def commit(*_a: Any) -> None:
        return None

    serve(monkeypatch, bind_host=bind_host)
    set_current_auth(None)
    monkeypatch.setattr(crawl_sources, "_approve", approve)
    monkeypatch.setattr(crawl_sources, "_commit", commit)
    monkeypatch.setattr(crawl_sources.source_gates, "require_fleet", AsyncMock())
    request = KnowledgeSourceAddInput(
        org="org",
        namespace="team",
        name="workspace",
        kind="gdrive",
        credential_mode="crawl",
        credential="key",
        crawl_options=_crawl_options("one@example.com"),
    )
    await crawl_sources.add(
        request, name="workspace", kind="gdrive", config={}, items=[], tier="", tier_override=""
    )
    assert [source.created_by for source in approved] == [creator]


@pytest.mark.asyncio
async def test_a_crawl_check_names_a_turned_off_api_and_releases_no_source(
    world: dict[str, list[Any]], in_request: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a crawl check whose directory read meets an API its admin turned off
    is refused as a credential, or when a passing check, which tries the delegated
    authority and not the API the turns call, releases a source held for that answer or
    does not say how to."""
    off = {"reason": "accessnotconfigured", "action": DISABLED_ACTION, "at": "2020-01-01"}
    held = {"status": "upstream_disabled", "error": "off", "disabled": off}
    turned_off = {"error": {"errors": [{"reason": "accessNotConfigured"}]}}
    answers: list[Any] = [turned_off, None]
    writes: list[Any] = []

    async def prepare() -> None:
        if (answer := answers.pop(0)) is not None:
            _vendor.raise_for_status(httpx.Response(403, json=answer), "delegated read")

    async def resolve(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(prepare=prepare)

    async def permit(_src: KnowledgeSource) -> Any:
        return SimpleNamespace(validate=AsyncMock())

    async def read_states(*_a: Any, **_k: Any) -> dict[str, dict[str, str]]:
        return {_SOURCE.name: {"state_value": "", "detail": json.dumps(held)}}

    async def write_state(*_a: Any, **kw: Any) -> None:
        writes.append(kw)

    monkeypatch.setattr(crawl_sources, "require_operator", permit)
    monkeypatch.setattr(crawl_sources.crawl_authority, "resolve", resolve)
    monkeypatch.setattr(sources.store, "read_states", read_states)
    monkeypatch.setattr(sources.store, "write_state", write_state)
    check = KnowledgeSourceCheckInput(org="org", namespace="team", name="workspace")
    refused = await sources.handle_knowledge_source_check(check)
    assert not refused.reachable
    assert refused.summary.startswith(
        "upstream_disabled: the upstream API is turned off (accessnotconfigured)"
    )
    passed = await sources.handle_knowledge_source_check(check)
    assert passed.reachable
    assert passed.summary.startswith("the delegated read-only authority was accepted")
    assert passed.summary.endswith("sync the source now to try it again")
    assert writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["add", "rotate", "update"])
async def test_a_crawl_registration_refuses_a_turned_off_api_as_such(
    in_request: None, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a crawl add, rotate or update whose directory read meets an API its admin
    turned off is refused as the authority, or a plain refusal stops reading as one."""
    info = {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED"}
    answers: list[Any] = [
        {"error": {"status": "PERMISSION_DENIED", "details": [info]}},
        {"error": {"errors": [{"reason": "forbidden"}]}},
    ]

    async def approve(*_a: Any, **_k: Any) -> Any:
        _vendor.raise_for_status(httpx.Response(403, json=answers[0]), "delegated read")

    monkeypatch.setattr(crawl_sources, "_approve", approve)
    monkeypatch.setattr(crawl_sources, "_draft", AsyncMock())
    monkeypatch.setattr(crawl_sources.crawl_authority, "validate_indexed", AsyncMock())
    monkeypatch.setattr(crawl_sources.crawl_authority, "open_credential", lambda _src: "key")
    monkeypatch.setattr(crawl_sources.source_gates, "require_fleet", AsyncMock())
    added = KnowledgeSourceAddInput(
        org="org",
        namespace="team",
        name="workspace",
        kind="gdrive",
        credential_mode="crawl",
        credential="key",
        crawl_options=_crawl_options("one@example.com"),
        dry_run=True,
    )
    updated = KnowledgeSourceUpdateInput(
        org="org", namespace="team", name="workspace", crawl_options=_crawl_options("a@example.com")
    )
    calls = {
        "add": lambda: crawl_sources.add(
            added,
            name="workspace",
            kind="gdrive",
            config={},
            items=_SOURCE.items,
            tier="",
            tier_override="",
        ),
        "rotate": lambda: crawl_sources.rotate(_SOURCE, "key"),
        "update": lambda: crawl_sources.update(_SOURCE, updated),
    }
    with pytest.raises(ValidationError) as off:
        await calls[op]()
    detail = off.value.to_detail()
    assert (detail["code"], detail["reason"]) == ("SOURCE_UNREACHABLE", "upstream_disabled")
    assert str(off.value).startswith("the upstream API is turned off (service_disabled)")
    answers.pop(0)
    with pytest.raises(ValidationError) as plain:
        await calls[op]()
    assert plain.value.to_detail()["code"] == "CREDENTIAL_REFUSED"


async def test_an_approved_key_is_stored_sealed_under_the_sealing_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an approval seals the key through a helper the sources module no longer
    has, or stores it where the sealing root does not open it."""
    draft = SimpleNamespace(deadline=time.monotonic() + 60, members=0, validate=AsyncMock())
    monkeypatch.setattr(crawl_sources, "_draft", AsyncMock(return_value=draft))
    monkeypatch.setattr(crawl_sources.gdrive, "parse_service_account", lambda _: "account")
    monkeypatch.setattr(
        crawl_sources.crawl_authority, "configured_bounds", lambda: SimpleNamespace(body_bytes=1)
    )
    expansion = SimpleNamespace(people=["ana@example.com"], customer="C0acme")
    monkeypatch.setattr(crawl_sources.crawl_expansion, "expand", AsyncMock(return_value=expansion))
    monkeypatch.setattr(crawl_sources.crawl_delegation, "require_read_only", AsyncMock())
    monkeypatch.setattr(crawl_sources, "current_auth", lambda: object())
    monkeypatch.setattr(
        crawl_sources.source_registration,
        "capture",
        AsyncMock(return_value=("admin@example.com", "approval")),
    )
    source, _ = await crawl_sources._approve(_SOURCE, "service-account-key", expected=None)
    assert unseal(sources._SECRET_PURPOSE, source.secret_enc) == "service-account-key"
    assert (source.credential_enc, source.crawl_customer_id) == ("", "C0acme")
    assert draft.members == 1
