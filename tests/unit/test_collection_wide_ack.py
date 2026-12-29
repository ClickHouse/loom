"""The acknowledgement of a source read by every reader of its collection: which sources
need one, what its hash binds, how a registration stores it or its due stamp, and how a
grant that widens an acknowledged source renews it."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from server.auth.context import caller_in
from server.auth.jwt import AuthInfo
from server.clients import _vendor, notion
from server.core import governance_fields, request_work
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    BadConfigError,
    LoomServerError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.app.collection_readers import Readers, Widened
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceWorkerAssignPreviewInput,
)
from server.knowledge.app import assigned_sources
from server.knowledge.app import collection_wide_ack as cwa
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import exposure
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import ExposureRoot
from server.knowledge.domain.mail_guard import SHAPE, MailConfig
from server.knowledge.domain.mcp_worker_source import WorkerSourceHistory
from server.knowledge.domain.sources import KnowledgeSource
from server.observability import invocation
from tests.unit.principals import acting_as, principal
from tests.unit.test_assigned_source import HOME, HOST, ORG, _assign, _body, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_assigned_switch_plan import MIRROR, _World
from tests.unit.test_assigned_switch_plan import world as world  # the fixture

_PERMS = {"document_permissions": "N"}
# A mail source's card fields: one mailbox, and the same with a second one added.
_HELP = MailConfig(SHAPE, ("help@acme.example.com",))
_HELP_SALES = MailConfig(SHAPE, ("help@acme.example.com", "sales@acme.example.com"))
# The time `collection_wide_ack` reads (`_fixed_clock`), a deadline that has not come by
# it and one that has.
_NOW = datetime(2026, 6, 1, tzinfo=UTC)
_LATER = (_NOW + timedelta(days=30)).isoformat()
_PAST = (_NOW - timedelta(days=30)).isoformat()


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every deadline is judged at `_NOW`, never by the wall clock."""
    monkeypatch.setattr(cwa, "utc_now", lambda: _NOW)


def _native(kind: str = "notion", **fields: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="wiki",
        kind=kind,
        source_id="s-1",
        config={},
        **{
            "items": [{"type": "page", "id": "p1", "title": "Handbook"}],
            "credential_mode": "shared",
            **fields,
        },
    )


def _assigned(items: str = "[]", **fields: Any) -> KnowledgeSource:
    history = WorkerSourceHistory("", "mcp", "{}", items, "{}")
    return _native(
        "mcp",
        credential_mode="worker",
        worker_subject="sa:acme:reader",
        worker_history=history,
        **fields,
    )


# -- which sources need it


def test_the_gate_constant_names_the_acknowledgement_migration() -> None:
    """Fails when the constant, the governance fields' mark and the file's number differ:
    an add would be refused, or a field journalled, before every process keeps them."""
    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    files = sorted(p.name for p in migrations.glob("*_collection_wide_ack_gate.sql"))
    assert files == [f"{exposure.COLLECTION_WIDE_ACK_MIGRATION:03d}_collection_wide_ack_gate.sql"]
    assert governance_fields._SOURCE_ACK_SINCE == exposure.COLLECTION_WIDE_ACK_MIGRATION


def test_a_declaration_of_none_is_journalled_widening_and_per_item_restrictive() -> None:
    """Fails when a first declaration of `none`, or a change from `per_item` to `none`, which
    lets a withheld worker source serve its copies, is not journalled as widening, or a
    change from `none` to `per_item`, which holds them, as restrictive."""
    rule = governance_fields.GOVERNED_FIELDS[("loom.knowledge_sources", "upstream_rights")]
    effects = {
        (old, new): governance_fields.effect_of(rule, old, new)[0]
        for old, new in (("", "none"), ("per_item", "none"), ("none", "per_item"))
    }
    assert effects == {
        ("", "none"): {"widening"},
        ("per_item", "none"): {"widening"},
        ("none", "per_item"): {"restrictive"},
    }


def test_a_collection_wide_source_with_restricting_upstream_needs_one() -> None:
    assert exposure.needs_ack(_native(), _PERMS)


def test_a_kind_meant_for_the_whole_namespace_needs_none() -> None:
    assert not exposure.needs_ack(_native(), {"document_permissions": "-"})


def test_a_per_item_or_observed_source_needs_none() -> None:
    assert not exposure.needs_ack(_native(access=domain.MIRRORED_ACCESS), _PERMS)
    assert not exposure.needs_ack(_native(access=domain.OBSERVED_ACCESS), _PERMS)


def test_a_chat_source_needs_one_only_for_private_channels_read_collection_wide() -> None:
    assert not exposure.needs_ack(_native("slack"), _PERMS)
    private = {"private_channels": {"access": "namespace"}}
    assert exposure.needs_ack(_native("slack", kind_options=private), _PERMS)


def test_a_worker_source_needs_one_when_it_declares_per_item_rights_or_carries_mail() -> None:
    assert exposure.needs_ack(_assigned(upstream_rights={"value": "per_item"}), {})
    assert not exposure.needs_ack(_assigned(upstream_rights={"value": "none"}), {})
    assert exposure.needs_ack(_assigned(upstream_rights={"value": "none"}), {}, by_card=True)


def test_a_worker_source_read_collection_wide_declares_its_rights() -> None:
    assert exposure.needs_declaration(_assigned())
    assert not exposure.needs_declaration(_assigned(upstream_rights={"value": "none"}))
    assert not exposure.needs_declaration(_assigned(access=domain.MIRRORED_ACCESS))


# -- what the hash binds


def _roots(*ids: str, items: int = 1) -> list[ExposureRoot]:
    return [ExposureRoot(i, f"Root {i}", "container", items) for i in ids]


def test_the_hash_binds_the_roots_and_the_readers_not_the_counts() -> None:
    one = exposure.stored_exposure(_roots("a", "b"), counted=4)
    more_pages = exposure.stored_exposure(_roots("a", "b", items=9), counted=40)
    other_roots = exposure.stored_exposure(_roots("a", "c"), counted=4)
    assert exposure.ack_hash(one, 3) == exposure.ack_hash(more_pages, 3)
    assert exposure.ack_hash(one, 3) != exposure.ack_hash(one, 4)
    assert exposure.ack_hash(one, 3) != exposure.ack_hash(other_roots, 3)


async def test_a_worker_sources_exposure_names_the_items_of_its_history_row(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when a source assigned to a worker answers no roots, its items being kept in
    its history row rather than its items: its acknowledgement would bind the reader count
    alone, and a change of what it reads would not refuse a confirm."""
    one = _assigned(items='[{"id": "page-1"}]', upstream_rights={"value": "per_item"})
    found = await cwa.preview(one, adding=True)
    assert [r.id for r in found.exposure.roots] == ["page-1"]
    assert one.worker_history is not None
    two = replace(one, worker_history=replace(one.worker_history, items_json='[{"id": "p-2"}]'))
    assert (await cwa.preview(two, adding=True)).ack_hash != found.ack_hash


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (notion.RateLimited("rate limited", status=429), "SOURCE_UNREACHABLE"),
        (_vendor.Unreachable("no answer"), "SOURCE_UNREACHABLE"),
        (notion.VendorError("server error", status=502), "SOURCE_UNREACHABLE"),
        (notion.CredentialRefused("token revoked", status=401), "CREDENTIAL_REFUSED"),
    ],
)
async def test_a_failed_page_store_read_is_refused_as_the_probe_refuses_it(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, code: str
) -> None:
    """Fails when a rate limit, an outage or a refused token met while reading what a page
    store source exposes, in an add's dry run or confirm or a source card's Renew, answers
    an internal error rather than the refusal the add's probe answers."""
    from server.knowledge.app import notion_paths

    async def failing(*_: Any) -> Any:
        raise failure

    monkeypatch.setattr(notion_paths, "preview", failing)
    monkeypatch.setattr(notion_paths, "exposure", failing)
    for adding in (True, False):
        with pytest.raises(LoomServerError) as refused:
            await cwa.exposure_of(_native(), credential="ntn_example_token", adding=adding)
        assert refused.value.to_detail()["code"] == code


def test_the_item_roots_name_each_container_once() -> None:
    roots = exposure.item_roots([{"id": "a", "name": "A"}, {"id": "a"}, {"url": "u", "title": "U"}])
    assert [(r.id, r.title, r.kind) for r in roots] == [
        ("a", "A", "container"),
        ("u", "U", "container"),
    ]


def test_the_summary_keeps_the_first_roots_and_counts_the_rest() -> None:
    found = exposure.stored_exposure(_roots(*(f"r{i:02}" for i in range(25))), counted=0)
    kept = exposure.summary(found)
    assert len(kept["roots"]) == exposure.SUMMARY_ROOTS
    assert kept["more_roots"] == 5
    assert kept["roots"][0]["id"] == "r00"


def test_an_assigned_row_keeps_the_acknowledgement_in_its_options() -> None:
    row = exposure.with_ack(_assigned(), rights={"value": "none"}, due="2026-01-01T00:00:00")
    options = domain.json_object(row.worker_history.options_json)  # type: ignore[union-attr]
    assert options[domain.UPSTREAM_RIGHTS] == {"value": "none"}
    assert options[domain.ACK_DUE_AT] == "2026-01-01T00:00:00"
    cleared = exposure.with_ack(row, due="")
    assert domain.ACK_DUE_AT not in domain.json_object(cleared.worker_history.options_json)  # type: ignore[union-attr]


def test_the_access_rule_names_the_acknowledgement() -> None:
    acked = _native(collection_wide_ack={"at": "2026-01-01T00:00:00+00:00", "reader_count": 12})
    rule = domain.collection_wide(acked)
    assert (rule.reader_policy, rule.acknowledged_at, rule.reader_count) == (
        domain.POLICY_COLLECTION_WIDE,
        "2026-01-01T00:00:00+00:00",
        12,
    )
    assert domain.collection_wide(_native()).reader_count is None


async def test_an_update_adding_a_root_stamps_an_acknowledged_source_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an update that adds an item naming a new root keeps the acknowledgement
    of the narrower source as it stood, the card reading `ok` for a collection the person
    never saw, or when one that removes a root, a source holding none, or one holding a
    deadline already, is stamped. Once every live process keeps acknowledgements it is
    withheld at once; before that it is due with no deadline, which no replica withholds
    and the first stamp pass after the mark gives one."""
    ack = {"at": "2026-01-01T00:00:00+00:00", "reader_count": 3}
    held = _native(collection_wide_ack=ack)
    wider = replace(held, items=[*held.items, {"type": "page", "id": "p2", "title": "Runbook"}])
    _gate(monkeypatch, person=True, keeping=True)
    stamped = await cwa.regrown(held, wider)
    assert cwa.state(stamped) == "withheld" and stamped.collection_wide_ack == ack
    assert await cwa.regrown(wider, held) is held
    assert (await cwa.regrown(held, replace(wider, ack_due_at=_LATER))).ack_due_at == _LATER
    bare = _native()
    assert (await cwa.regrown(bare, replace(bare, items=wider.items))).ack_due_at == ""
    _gate(monkeypatch, person=True, keeping=False)
    due = await cwa.regrown(held, wider)
    assert (due.collection_wide_ack, due.ack_due_at) == ({}, "")
    assert cwa.state(due) == "ack_due" and cwa._due_unstamped(due, by_card=False)
    assert (await cwa.regrown(held, replace(wider, ack_due_at=_LATER))).ack_due_at == _LATER


# -- a registration


# The address an account verified, and the handle its grant is written under.
_ALIASED = {"ada@corp.example.com": "ada"}


@pytest.fixture
def readers(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The people the collection's grants admit besides `ada`, who reads it too, as a
    one-item list a test changes. Her verified address writes a grant under her handle."""
    count = [2]

    async def widened(org: str, namespaces: Any, adding: Any, **_: Any) -> dict[str, Widened]:
        people = frozenset({f"p{i}@example.com" for i in range(count[0])} | {"ada"})
        after = people | {s.lower() for s in adding if "@" in s}
        return {ns: Widened(Readers(people), Readers(after), after - people) for ns in namespaces}

    async def canonical(org: str, subject: str, **_: Any) -> str:
        return _ALIASED.get(subject.lower(), subject)

    monkeypatch.setattr(cwa.collection_readers, "widened_in", widened)
    monkeypatch.setattr(cwa, "canonical_subject", canonical)
    return count


def _gate(monkeypatch: pytest.MonkeyPatch, *, person: bool, keeping: bool) -> None:
    async def kept() -> bool:
        return keeping

    monkeypatch.setattr(cwa.document_rules, "person_over_http", lambda **_: person)
    monkeypatch.setattr(cwa, "keeping", kept)


async def test_an_unread_fleet_refuses_the_call_rather_than_skip_the_acknowledgement(
    monkeypatch: pytest.MonkeyPatch, _acknowledgements_not_kept: Any
) -> None:
    """Fails when a fleet whose versions cannot be read answers that acknowledgements are
    not kept yet: a person's add would be stored due, and a grant land neither checked nor
    stamped, on a transient read failure. A grant to no person, and the check after a
    write, read no fleet, so they never refuse."""
    state: list[bool | None] = [None]

    async def fleet_state_cached(migration: int) -> bool | None:
        assert migration == exposure.COLLECTION_WIDE_ACK_MIGRATION
        return state[0]

    monkeypatch.setattr(cwa.instances, "fleet_state_cached", fleet_state_cached)
    monkeypatch.setattr(cwa, "keeping", _acknowledgements_not_kept)
    with pytest.raises(BackendUnavailableError) as refused:
        await cwa.keeping()
    assert refused.value.to_detail()["retryable"] is True
    with pytest.raises(BackendUnavailableError):
        await cwa.stamp_widened("acme", "docs", ["bo@example.com"])
    assert (await cwa.stamp_widened("acme", "docs", ["agent:ci"])).state == "inert"
    assert await cwa.stamp_written("acme", cwa.Widening.inert("docs")) == []
    for kept in (False, True):
        state[0] = kept
        assert await cwa.keeping() is kept


async def test_a_person_without_the_hash_is_refused(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    _gate(monkeypatch, person=True, keeping=True)
    with pytest.raises(ValidationError) as refused:
        await cwa.register(_native(), sent=None, needs=True)
    assert refused.value.extra["reason"] == "acknowledgement_required"


async def test_a_person_without_a_declaration_is_refused(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    _gate(monkeypatch, person=True, keeping=True)
    with pytest.raises(ValidationError) as refused:
        await cwa.register(_assigned(), sent=None, needs=False, declaration_missing=True)
    assert refused.value.extra["reason"] == "upstream_rights_missing"


async def test_a_bot_or_an_older_fleet_stores_the_source_due(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when a bot's add once every live process keeps acknowledgements serves the
    source, or an add before then stores a deadline, which would withhold a source the
    grace period is to keep serving: the first stamp pass after the mark stores it."""
    for person, keeping, withheld in ((False, True, True), (True, False, False)):
        _gate(monkeypatch, person=person, keeping=keeping)
        out = await cwa.register(_native(), sent=None, needs=True)
        assert bool(out.src.ack_due_at) is withheld and not out.src.collection_wide_ack
        assert cwa.withheld(out.src) is withheld
        assert [(a.field, a.reason) for a in out.applied] == [
            ("collection_wide_ack", "acknowledgement_due")
        ]


async def test_the_dry_runs_hash_stores_the_acknowledgement(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    _gate(monkeypatch, person=True, keeping=True)
    src = _native("gdrive", items=[{"type": "folder", "id": "f1", "name": "Team"}])
    sent = (await cwa.preview(src, adding=True)).ack_hash
    out = await cwa.register(src, sent=sent, needs=True)
    assert out.acknowledged and not out.applied
    assert out.src.collection_wide_ack["reader_count"] == 3
    # No person in the source's options: the journal's record of the write names them.
    assert "person" not in out.src.collection_wide_ack
    readers[0] = 3
    with pytest.raises(PreconditionFailedError) as changed:
        await cwa.register(src, sent=sent, needs=True)
    assert changed.value.extra["reason"] == "preview_changed"


async def test_a_stale_hash_before_the_fleet_keeps_acknowledgements_stores_the_source_due(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when a person's add whose hash no longer matches is refused before every live
    process keeps acknowledgements, when no add is refused, instead of stored due; from
    then on it is refused 409 preview_changed."""
    _gate(monkeypatch, person=True, keeping=False)
    src = _native("gdrive", items=[{"type": "folder", "id": "f1", "name": "Team"}])
    sent = (await cwa.preview(src, adding=True)).ack_hash
    readers[0] = 3
    out = await cwa.register(src, sent=sent, needs=True)
    assert cwa.state(out.src) == "ack_due" and not out.src.ack_due_at
    assert not out.src.collection_wide_ack and not out.acknowledged
    assert [(a.field, a.requested, a.reason) for a in out.applied] == [
        ("collection_wide_ack", sent, "acknowledgement_due")
    ]


async def test_a_stamp_before_the_mark_stores_no_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a stamp before every live process keeps acknowledgements, from an
    acknowledgement's own check after its write, withholds the source at once while an
    older replica serves it, or leaves the acknowledgement it outgrew, which reads `ok` so
    no stamp pass after the mark gives it a deadline. A deadline held already stays, and
    builds that cannot be read stamp as after the mark: the write has landed."""
    import contextlib

    from server.knowledge.app import sources as source_ops

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> Any:
        yield

    now: list[KnowledgeSource] = []

    async def get_source(*_: Any, **__: Any) -> KnowledgeSource:
        return now[0]

    written: list[KnowledgeSource] = []

    async def write(row: KnowledgeSource) -> None:
        written.append(row)

    async def unread() -> bool:
        raise BackendUnavailableError("versions unread", reason=cwa.FLEET_UNREAD)

    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(cwa.store, "get_source", get_source)
    monkeypatch.setattr(cwa, "_write", write)
    acked = _native("gdrive", collection_wide_ack={"at": "2026-01-01T00:00:00+00:00"})
    stale = [cwa.Stale(acked, 3, 4)]
    _gate(monkeypatch, person=True, keeping=False)
    now[:] = [acked]
    assert [d.name for d in await cwa._stamp(stale)] == ["wiki"]
    [row] = written
    assert (row.collection_wide_ack, row.ack_due_at, cwa.state(row)) == ({}, "", "ack_due")
    now[:] = [replace(acked, ack_due_at=_LATER)]
    await cwa._stamp(stale)
    assert len(written) == 1
    monkeypatch.setattr(cwa, "keeping", unread)
    now[:] = [acked]
    await cwa._stamp(stale)
    assert cwa.state(written[-1]) == "withheld"


async def test_readers_unread_after_an_acknowledgement_stamp_the_source_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when readers that cannot be read again after an acknowledged write raise into
    the call, which answers an error for a source that landed, instead of stamping the
    source due as a widening would."""
    stamped: list[list[cwa.Stale]] = []

    async def unread(*_: Any) -> Readers:
        raise ConnectionError("store down")

    async def stamp(stale: list[cwa.Stale]) -> list[cwa.AckDue]:
        stamped.append(stale)
        return []

    monkeypatch.setattr(cwa.collection_readers, "readers", unread)
    monkeypatch.setattr(cwa, "_stamp", stamp)
    src = _native(collection_wide_ack={"at": "2026-01-01T00:00:00+00:00", "reader_count": 3})
    await cwa.recheck(src)
    [[due]] = stamped
    assert (due.src, due.reader_count, due.reader_count_after) == (src, 3, 3)


async def test_a_stamp_that_fails_after_an_acknowledgement_fails_the_call(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when a stamp that fails after an acknowledged write is only logged: a grant
    that landed after the acknowledgement counted its readers, and whose own check after
    its write ran before the acknowledgement's write landed, stamped nothing, so the call
    would answer an acknowledgement its readers outgrew."""
    import contextlib

    from server.knowledge.app import sources as source_ops

    _gate(monkeypatch, person=True, keeping=True)
    monkeypatch.setattr(cwa.document_rules, "require_person", lambda *_a, **_k: None)

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> Any:
        yield

    src = _native("gdrive", items=[{"type": "folder", "id": "f1", "name": "Team"}])

    async def fresh(*_: Any) -> KnowledgeSource:
        return src

    written: list[KnowledgeSource] = []

    async def write(row: KnowledgeSource) -> None:
        written.append(row)
        readers[0] += 1  # the grant lands after the acknowledgement counted its readers

    async def failing(stale: list[cwa.Stale]) -> list[cwa.AckDue]:
        raise ConnectionError("store down")

    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "fresh_under_lease", fresh)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa, "_stamp", failing)
    sent = (await cwa.preview(src, adding=False)).ack_hash
    with pytest.raises(ConnectionError):
        await cwa.acknowledge(src, sent=sent, rights=None)
    [row] = written
    assert row.collection_wide_ack["reader_count"] == 3 and not row.ack_due_at


async def test_an_add_starts_its_index_before_it_reads_its_readers_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the readers read after an add runs before its index starts: a failure
    there would leave a stored source that never syncs."""
    from server.knowledge.app import sources as source_ops

    started: list[str] = []

    async def recheck(src: KnowledgeSource) -> None:
        assert started == [src.name]

    monkeypatch.setattr(source_ops.catalog_admin, "start_index", lambda s: started.append(s.name))
    monkeypatch.setattr(cwa, "recheck", recheck)
    await source_ops._after_add(_native())
    assert started == ["wiki"]


async def test_a_per_item_declaration_sent_alone_is_refused_or_stored_due(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when a worker source declared `per_item` without the hash, which leaves it
    needing an acknowledgement it does not hold, is stored with neither the
    acknowledgement nor a due stamp: a person's declaration is refused once every live
    process keeps acknowledgements, and stored due before."""
    import contextlib

    from server.knowledge.app import sources as source_ops

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> Any:
        yield

    src = _assigned(upstream_rights={"value": "none"})

    async def fresh(*_: Any) -> KnowledgeSource:
        return src

    written: list[KnowledgeSource] = []

    async def write(row: KnowledgeSource) -> None:
        written.append(row)

    async def nothing(*_: Any) -> None:
        return None

    async def unsaid(*_: Any) -> cwa.CardSays:
        return cwa.CardSays()

    monkeypatch.setattr(cwa.document_rules, "require_person", lambda *_a, **_k: None)
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "fresh_under_lease", fresh)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa, "recheck", nothing)
    monkeypatch.setattr(cwa, "stored_says", unsaid)
    _gate(monkeypatch, person=True, keeping=True)
    with pytest.raises(ValidationError) as refused:
        await cwa.acknowledge(src, sent=None, rights="per_item")
    assert refused.value.extra["reason"] == "acknowledgement_required" and written == []
    _gate(monkeypatch, person=True, keeping=False)
    await cwa.acknowledge(src, sent=None, rights="per_item")
    [row] = written
    assert row.upstream_rights["value"] == "per_item"
    assert cwa.state(row) == "ack_due" and not row.ack_due_at and not row.collection_wide_ack


async def test_an_acknowledgement_reads_what_the_source_exposes_before_the_lease(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when the source card's Renew reads what a source exposes under the namespace's
    sources lease, holding every other source write behind a page store's upstream reads,
    or confirms a row changed since that read against the exposure read before it."""
    import contextlib

    from server.knowledge.app import sources as source_ops

    _gate(monkeypatch, person=True, keeping=True)
    monkeypatch.setattr(cwa.document_rules, "require_person", lambda *_a, **_k: None)
    held = [False]

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> Any:
        held[0] = True
        try:
            yield
        finally:
            held[0] = False

    src = _native("gdrive", items=[{"type": "folder", "id": "f1", "name": "Team"}])
    now = [src]

    async def fresh(*_: Any) -> KnowledgeSource:
        return now[0]

    reads: list[tuple[bool, list[str]]] = []
    exposure_of = cwa.exposure_of

    async def recorded(s: KnowledgeSource, **kw: Any) -> Any:
        reads.append((held[0], [i["id"] for i in s.items]))
        return await exposure_of(s, **kw)

    written: list[KnowledgeSource] = []

    async def write(row: KnowledgeSource) -> None:
        written.append(row)

    async def recheck(row: KnowledgeSource) -> None:
        return None

    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "fresh_under_lease", fresh)
    monkeypatch.setattr(cwa, "exposure_of", recorded)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa, "recheck", recheck)
    sent = (await cwa.preview(src, adding=False)).ack_hash
    reads.clear()
    await cwa.acknowledge(src, sent=sent, rights=None)
    assert reads == [(False, ["f1"])]
    assert written[0].collection_wide_ack["reader_count"] == 3
    # A row changed since is read again under the lease, against which the hash fails.
    now[0] = replace(src, items=[{"type": "folder", "id": "f2", "name": "Other"}])
    reads.clear()
    with pytest.raises(PreconditionFailedError) as changed:
        await cwa.acknowledge(src, sent=sent, rights=None)
    assert changed.value.extra["reason"] == "preview_changed"
    assert reads == [(False, ["f1"]), (True, ["f2"])]


async def test_an_acknowledgement_that_ends_a_withhold_asks_for_a_full_sync(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when a source acknowledged past its deadline, native or assigned to a worker,
    is not asked under the lease, before its write, for the full sync that takes what its
    turns kept out while withheld, when one that was not withheld is asked, or when a
    request that fails lets the acknowledgement land without it."""
    import contextlib

    from server.knowledge.app import sources as source_ops

    _gate(monkeypatch, person=True, keeping=True)
    monkeypatch.setattr(cwa.document_rules, "require_person", lambda *_a, **_k: None)
    leased: list[bool] = [False]
    events: list[str] = []

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> Any:
        leased[0] = True
        yield
        leased[0] = False

    items = [{"type": "folder", "id": "f1", "name": "Team"}]
    now = [_native("gdrive", items=items, ack_due_at=_PAST)]

    async def fresh(*_: Any) -> KnowledgeSource:
        return now[0]

    async def write(row: KnowledgeSource) -> None:
        events.append("write")

    async def nothing(*_: Any) -> None:
        return None

    async def unsaid(*_: Any) -> cwa.CardSays:
        return cwa.CardSays()

    asked: list[KnowledgeSource] = []
    fail = [False]

    async def request_turn_after(row: KnowledgeSource) -> None:
        assert leased[0]
        if fail[0]:
            raise ConnectionError("store down")
        events.append("asked")
        asked.append(row)

    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "fresh_under_lease", fresh)
    monkeypatch.setattr(source_ops, "request_turn_after", request_turn_after)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa, "recheck", nothing)
    monkeypatch.setattr(cwa, "stored_says", unsaid)
    assert cwa.withheld(now[0])
    sent = (await cwa.preview(now[0], adding=False)).ack_hash
    await cwa.acknowledge(now[0], sent=sent, rights=None)
    [row] = asked
    assert row.collection_wide_ack["at"] and not row.ack_due_at and not cwa.withheld(row)
    assert events == ["asked", "write"]
    # One due with a deadline ahead was not withheld, so its turns fetched as before.
    now[0] = _native("gdrive", items=items, ack_due_at=_LATER)
    await cwa.acknowledge(now[0], sent=sent, rights=None)
    assert len(asked) == 1
    # A worker source whose declaration ends its withhold is asked too.
    now[0] = _assigned(ack_due_at=_PAST)
    await cwa.acknowledge(now[0], sent=None, rights="none")
    assert len(asked) == 2 and asked[1].upstream_rights["value"] == "none"
    # A request that fails fails the acknowledgement before its write.
    events.clear()
    now[0] = _native("gdrive", items=items, ack_due_at=_PAST)
    fail[0] = True
    with pytest.raises(ConnectionError):
        await cwa.acknowledge(now[0], sent=sent, rights=None)
    assert events == []


async def test_a_full_sync_asked_at_a_withholds_end_outlives_a_turn_already_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the request a withhold's end makes of a native source leaves a full
    request that waits as it stands: a turn that took it read the withheld row, fetched
    nothing, and its end clears the request it read. A worker source's request is the
    full turn's, which a turn claimed on the withheld row cannot answer."""
    import json

    from server.knowledge.app import sources as source_ops

    waiting = {"requested_at": "2026-05-31T00:00:00.000000+00:00", "full": True}
    changes: list[dict[str, Any]] = []
    turns: list[KnowledgeSource] = []

    async def read_state(src: KnowledgeSource) -> dict[str, str]:
        return {"state_value": "", "detail": json.dumps(waiting)}

    async def update_state(src: KnowledgeSource, state: Any, change: Any, **_: Any) -> None:
        changes.append(change)

    async def request_full_turn(src: KnowledgeSource, **_: Any) -> None:
        turns.append(src)

    monkeypatch.setattr(source_ops, "_read_state", read_state)
    monkeypatch.setattr(source_ops, "_update_state", update_state)
    monkeypatch.setattr(source_ops, "request_full_turn", request_full_turn)
    await source_ops.request_turn_after(_native("gdrive"))
    [change] = changes
    assert change["full"] is True and change["requested_at"] > waiting["requested_at"]
    await source_ops.request_turn_after(_assigned())
    assert [t.kind for t in turns] == ["mcp"] and len(changes) == 1


# -- a grant


def _acked(count: int) -> KnowledgeSource:
    ack = {"at": "2026-01-01T00:00:00+00:00", "reader_count": count, "preview_sha256": "a" * 64}
    return _native("gdrive", collection_wide_ack=ack)


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch, readers: list[int]) -> list[KnowledgeSource]:
    sources = [_acked(3)]

    async def below(org: str, namespace: str) -> list[str]:
        return [namespace]

    async def acknowledged_in(org: str, names: list[str]) -> list[KnowledgeSource]:
        return [s for s in sources if s.namespace in names]

    monkeypatch.setattr(cwa.collection_readers, "below", below)
    monkeypatch.setattr(cwa.store, "acknowledged_in", acknowledged_in)
    return sources


async def _stale(*subjects: str) -> list[cwa.Stale]:
    return (await cwa.widened_by("acme", "docs", subjects)).stale


async def _renew(subject: str, *, dry_run: bool = False, sha: str = "") -> cwa.GrantRenewal:
    return await cwa.renew_for_grant(
        "acme", "docs", subject, "viewer", op="grants.create", dry_run=dry_run, preview_sha256=sha
    )


async def test_a_grant_that_adds_a_reader_lists_the_source(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    _gate(monkeypatch, person=True, keeping=True)
    out = await _renew("bo@example.com", dry_run=True)
    assert out.renewal is not None
    [renewal] = out.renewal.renewals
    assert (renewal.name, renewal.reader_count, renewal.reader_count_after) == ("wiki", 3, 4)
    assert out.renewal.preview_sha256 and not out.renewal.renewals_truncated


async def test_an_agent_or_a_reader_already_counted_adds_none(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    _gate(monkeypatch, person=True, keeping=True)
    assert await _stale("agent:helper") == []
    assert await _stale("public") == []
    assert await _stale("p0@example.com") == []


async def test_a_grant_that_adds_no_one_is_not_stale_after_the_count_drifted(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource], readers: list[int]
) -> None:
    """Fails when a grant that adds no reader is refused stale because the readers of an
    `everyone` grant or a group grew since the count was stored: an elevation, or a grant
    to someone who reads, would list a source it does not widen."""
    _gate(monkeypatch, person=True, keeping=True)
    readers[0] = 4  # five people read now, against the three acknowledged
    assert await _stale("p0@example.com") == []
    [stale] = await _stale("bo@example.com")
    assert (stale.reader_count, stale.reader_count_after) == (3, 6)


async def test_an_address_of_a_person_who_reads_adds_no_one(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    """Fails when a grant to the verified address of someone who reads, written under their
    handle, counts the address as a new reader: the grant would be refused stale, or its
    confirm would store a count one past who reads."""
    _gate(monkeypatch, person=True, keeping=True)
    assert await _stale("Ada@Corp.example.com") == []
    out = await _renew("ada@corp.example.com", dry_run=True)
    assert out.renewal is not None and out.renewal.renewals == []
    stamped: list[list[cwa.Stale]] = []

    async def stamp(stale: list[cwa.Stale]) -> list[cwa.AckDue]:
        stamped.append(list(stale))
        return []

    monkeypatch.setattr(cwa, "_stamp", stamp)
    await cwa.stamp_widened("acme", "docs", ["ada@corp.example.com", "ada"])
    assert stamped == [[]]


async def test_a_source_that_no_longer_takes_one_is_not_checked(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    """Fails when an acknowledgement a source kept after its need ended (a chat source back
    to members-only private channels, a worker source declared `none`) still refuses or
    stamps a grant."""
    _gate(monkeypatch, person=True, keeping=True)
    ack = held[0].collection_wide_ack
    held[:] = [
        _native("slack", collection_wide_ack=ack),
        _assigned(collection_wide_ack={}, upstream_rights={"value": "none"}),
    ]
    assert await _stale("bo@example.com") == []
    private = {"private_channels": {"access": "namespace"}}
    held[:] = [_native("slack", collection_wide_ack=ack, kind_options=private)]
    assert [s.src.kind for s in await _stale("bo@example.com")] == ["slack"]


async def test_a_source_removed_since_its_read_is_neither_stamped_nor_renewed(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    """Fails when a grant answers 404 or 409 about a source removed, or replaced, between
    the grant's check and its stamp or renewal: there is nothing left to stamp."""
    import contextlib

    from server.knowledge.app import sources as source_ops

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> Any:
        yield

    now: list[KnowledgeSource | None] = [None]

    async def get_source(*_: Any, **__: Any) -> KnowledgeSource | None:
        return now[0]

    written: list[KnowledgeSource] = []

    async def write(row: KnowledgeSource) -> None:
        written.append(row)

    async def recheck(src: KnowledgeSource) -> None:
        return None

    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(cwa.store, "get_source", get_source)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa, "recheck", recheck)
    _gate(monkeypatch, person=True, keeping=True)
    stale = [cwa.Stale(held[0], 3, 4)]
    assert await cwa._stamp(stale) == []
    assert await cwa._renew(stale) == []
    now[0] = replace(held[0], source_id="s-2")
    assert await cwa._stamp(stale) == [] and written == []
    now[0] = held[0]
    assert [d.name for d in await cwa._stamp(stale)] == ["wiki"]
    assert written and written[0].ack_due_at


async def test_a_grant_stamp_drops_this_process_reads_of_the_namespace(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    """Fails when a grant's stamp that withholds a source leaves this process serving it
    from the reads of its namespace it kept (`copy_freshness.forget_due`), or drops them
    for a source that holds a deadline already, which the stamp leaves as it was."""
    import contextlib

    from server.knowledge.app import sources as source_ops

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> Any:
        yield

    now = [held[0]]

    async def get_source(*_: Any, **__: Any) -> KnowledgeSource:
        return now[0]

    async def write(row: KnowledgeSource) -> None:
        return None

    forgotten: list[tuple[str, ...]] = []
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(cwa.store, "get_source", get_source)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa.copy_freshness, "forget_due", lambda *key: forgotten.append(key))
    _gate(monkeypatch, person=True, keeping=True)
    stale = [cwa.Stale(held[0], 3, 4)]
    await cwa._stamp(stale)
    assert forgotten == [("acme", "docs")]
    now[0] = replace(held[0], ack_due_at=_LATER)
    await cwa._stamp(stale)
    assert forgotten == [("acme", "docs")]


async def test_a_source_changed_since_the_grants_check_is_not_renewed(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    """Fails when a grant's renewal writes an acknowledgement over a source changed between
    the grant's check and its sources lease: one whose acknowledgement was dropped, that
    another grant stamped due, or that no longer takes one. The person confirmed the
    source as the check read it."""
    import contextlib

    from server.knowledge.app import sources as source_ops

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> Any:
        yield

    now = [held[0]]

    async def get_source(*_: Any, **__: Any) -> KnowledgeSource:
        return now[0]

    written: list[KnowledgeSource] = []

    async def write(row: KnowledgeSource) -> None:
        written.append(row)

    async def recheck(src: KnowledgeSource) -> None:
        return None

    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(cwa.store, "get_source", get_source)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa, "recheck", recheck)
    stale = [cwa.Stale(held[0], 3, 4)]
    for changed in (
        replace(held[0], collection_wide_ack={}),
        replace(held[0], ack_due_at="2026-02-01T00:00:00"),
        replace(held[0], access=domain.MIRRORED_ACCESS),
    ):
        now[0] = changed
        assert await cwa._renew(stale) == [] and written == []
    now[0] = held[0]
    assert await cwa._renew(stale) == stale
    [row] = written
    assert row.collection_wide_ack["reader_count"] == 4 and not row.ack_due_at


async def test_a_renewal_that_ends_a_withhold_asks_for_a_full_sync(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    """Fails when a grant's renewal of a source another grant left withheld stores the
    acknowledgement without first asking for the full sync that takes what its turns kept
    out meanwhile, or when the renewal of a source that was not withheld asks for one."""
    import contextlib

    from server.knowledge.app import sources as source_ops

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> Any:
        yield

    stamped = replace(held[0], ack_due_at=_PAST)
    now = [stamped]

    async def get_source(*_: Any, **__: Any) -> KnowledgeSource:
        return now[0]

    events: list[tuple[str, str]] = []

    async def write(row: KnowledgeSource) -> None:
        events.append(("write", row.ack_due_at))

    async def request_turn_after(row: KnowledgeSource) -> None:
        events.append(("asked", row.ack_due_at))

    async def recheck(src: KnowledgeSource) -> None:
        return None

    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "request_turn_after", request_turn_after)
    monkeypatch.setattr(cwa.store, "get_source", get_source)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa, "recheck", recheck)
    assert cwa.withheld(stamped)
    stale = [cwa.Stale(stamped, 3, 4)]
    assert await cwa._renew(stale) == stale
    assert events == [("asked", ""), ("write", "")]
    events.clear()
    now[0] = held[0]
    stale = [cwa.Stale(held[0], 3, 4)]
    assert await cwa._renew(stale) == stale
    assert events == [("write", "")]


def test_the_card_states_the_acknowledgement_only_of_a_source_that_takes_one() -> None:
    """Fails when the source card offers Renew on a collection-wide source that takes no
    acknowledgement, which the server refuses as having nothing to preview, or reads a
    source a grant stamped as acknowledged."""
    acked = {"at": "2026-01-01T00:00:00+00:00", "reader_count": 3}
    assert cwa.state(_native("slack")) is None
    assert cwa.state(_native("gdrive")) == "ack_due"
    assert cwa.state(_native("gdrive", collection_wide_ack=acked)) == "ok"
    stamped = _native("gdrive", collection_wide_ack=acked, ack_due_at=_LATER)
    assert cwa.state(stamped) == "ack_due"
    assert cwa.state(_assigned()) == "declaration_due"
    assert cwa.state(_assigned(upstream_rights={"value": "none"})) is None
    assert cwa.state(_assigned(upstream_rights={"value": "per_item"})) == "ack_due"
    assert cwa.state(_native("gdrive", access=domain.MIRRORED_ACCESS)) is None


def test_a_due_source_is_withheld_from_its_deadline() -> None:
    """Fails when a source due an acknowledgement or a declaration still serves past its
    stored deadline, is withheld before it, or serves on a deadline that cannot be read,
    which `state` takes for one already past."""
    due = _native("gdrive", ack_due_at=_LATER)
    assert cwa.state(due) == "ack_due" and not cwa.withheld(due)
    for held in (
        _native("gdrive", ack_due_at=_PAST),
        _native("gdrive", ack_due_at="not a time"),
        _assigned(ack_due_at=_PAST),
        _native("gdrive", collection_wide_ack={"at": _PAST, "reader_count": 2}, ack_due_at=_PAST),
    ):
        assert cwa.state(held) == "withheld" and cwa.withheld(held), held
    assert cwa.state(_assigned(ack_due_at=_LATER)) == "declaration_due"
    # Due with no deadline yet: it serves until a stamp pass stores one.
    assert not cwa.withheld(_native("gdrive"))
    assert not cwa.withheld(_native("slack", ack_due_at=_PAST))


def test_a_worker_source_carrying_mail_takes_one_on_its_card() -> None:
    """Fails when a worker source that declares `none` but carries mail, which a bot stored
    due, shows no acknowledgement row and no Renew, though its update's dry run answers
    one: its card's mail counts, and a list that reads no card goes by the due stamp."""
    declined = _assigned(upstream_rights={"value": "none"})
    assert cwa.state(declined, by_card=True) == "ack_due"
    assert cwa.state(replace(declined, ack_due_at=_LATER)) == "ack_due"


async def test_a_grant_without_the_hash_or_from_a_bot_is_stale(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    _gate(monkeypatch, person=True, keeping=True)
    with pytest.raises(PreconditionFailedError) as stale:
        await _renew("bo@example.com")
    assert stale.value.extra["reason"] == "acknowledgement_stale"
    assert stale.value.extra["sources"] == ["docs/wiki"]
    sha = (await _renew("bo@example.com", dry_run=True)).renewal.preview_sha256  # type: ignore[union-attr]
    _gate(monkeypatch, person=False, keeping=True)
    with pytest.raises(PreconditionFailedError) as refused:
        await _renew("bo@example.com", sha=sha)
    assert refused.value.extra["reason"] == "acknowledgement_stale"


async def test_the_confirm_renews_at_the_new_count(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    _gate(monkeypatch, person=True, keeping=True)
    renewed: list[list[cwa.Stale]] = []

    async def renew(stale: list[cwa.Stale]) -> list[cwa.Stale]:
        renewed.append(list(stale))
        return list(stale)

    monkeypatch.setattr(cwa, "_renew", renew)
    sha = (await _renew("bo@example.com", dry_run=True)).renewal.preview_sha256  # type: ignore[union-attr]
    out = await _renew("bo@example.com", sha=sha)
    assert [r.reader_count_after for r in out.renewed] == [4]
    assert [s.reader_count_after for s in renewed[0]] == [4]
    with pytest.raises(PreconditionFailedError) as changed:
        await _renew("bo@example.com", sha="0" * 64)
    assert changed.value.extra["reason"] == "preview_changed"


async def test_nothing_is_checked_before_the_fleet_keeps_acknowledgements(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource], readers: list[int]
) -> None:
    """Fails when a grant checked before every live process keeps acknowledgements is
    stamped by the check after its write once the mark lands in between: a grant before
    the mark is neither checked nor stamped."""

    async def stamp(stale: list[cwa.Stale]) -> list[cwa.AckDue]:
        return [cwa.AckDue("docs", s.src.name, s.reader_count, s.reader_count_after) for s in stale]

    monkeypatch.setattr(cwa, "_stamp", stamp)
    _gate(monkeypatch, person=False, keeping=False)
    renewal = await _renew("bo@example.com")
    found = await cwa.stamp_widened("acme", "docs", ["bo@example.com"])
    assert renewal.renewed == [] and found.stale == []
    readers[0] = 3  # bo's grant lands: four read a source acknowledged at three
    for keeping in (False, True):
        _gate(monkeypatch, person=False, keeping=keeping)
        assert renewal.found is not None
        assert await cwa.stamp_written("acme", found, renewal.found) == []
    # A check that read nothing while keeping counts the source acknowledged by then.
    assert [
        d.readers_now for d in await cwa.stamp_written("acme", cwa.Widening.unread("docs"))
    ] == [4]


async def test_a_write_over_several_namespaces_reads_their_sources_once(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when a write of grants on several namespaces (a repository's maintainers, an
    import) reads the acknowledged sources once per namespace, or counts the readers of a
    namespace that holds none, before its write or after it."""
    _gate(monkeypatch, person=False, keeping=True)
    src = replace(_acked(3), namespace="b")
    reads: list[list[str]] = []
    counted: list[list[str]] = []
    stamped: list[str] = []
    widened = cwa.collection_readers.widened_in

    async def below(org: str, namespace: str) -> list[str]:
        return [namespace]

    async def acknowledged_in(org: str, names: list[str]) -> list[KnowledgeSource]:
        reads.append(names)
        return [src] if src.namespace in names else []

    async def counting(org: str, namespaces: Any, adding: Any, **kw: Any) -> Any:
        counted.append(list(namespaces))
        return await widened(org, namespaces, adding, **kw)

    async def stamp(stale: list[cwa.Stale]) -> list[cwa.AckDue]:
        stamped.extend(s.src.namespace for s in stale)
        return []

    monkeypatch.setattr(cwa.collection_readers, "below", below)
    monkeypatch.setattr(cwa.store, "acknowledged_in", acknowledged_in)
    monkeypatch.setattr(cwa.collection_readers, "widened_in", counting)
    monkeypatch.setattr(cwa, "_stamp", stamp)
    rows = [
        {"namespace": ns, "subject": subject}
        for ns, subject in (("a", "bo@example.com"), ("b", "bo@example.com"), ("c", "agent:x"))
    ]
    found = await cwa.stamp_by_namespace("acme", rows)
    assert [(w.namespace, w.state) for w in found] == [
        ("a", "unread"),
        ("b", "read"),
        ("c", "inert"),
    ]
    assert (reads, counted, stamped) == ([["a", "b"]], [["b"]], ["b"])
    await cwa.stamp_written("acme", *found)
    assert (reads[1:], counted[1:]) == ([["a", "b"]], [["b"]])


async def test_a_public_collection_is_widened_by_no_grant(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    _gate(monkeypatch, person=True, keeping=True)

    async def public(org: str, namespaces: Any, adding: Any, **_: Any) -> dict[str, Widened]:
        before = Readers(frozenset({"a@example.com"}), public=True)
        after = Readers(frozenset({"a@example.com", *adding}), public=True)
        return {ns: Widened(before, after, after.people - before.people) for ns in namespaces}

    monkeypatch.setattr(cwa.collection_readers, "widened_in", public)
    assert await _stale("group:eng", "bo@example.com") == []


class _Org:
    """The live grants (place, subject, rank) the readers are counted from, each place's
    lineage, each group's members, the people granted only elsewhere in the org, and the
    people each count of the org was asked about."""

    def __init__(self) -> None:
        self.grants: list[tuple[str, str, int]] = []
        self.lines = {"docs": ["docs"], "col-top": ["col-top"], "col-leaf": ["col-leaf", "col-top"]}
        self.members: dict[str, list[str]] = {}
        self.elsewhere: set[str] = set()
        self.asked: list[list[str]] = []

    def grant(self, place: str, *subjects: str, rank: int = 1) -> None:
        self.grants += [(place, s, rank) for s in subjects]


@pytest.fixture
def org(monkeypatch: pytest.MonkeyPatch) -> _Org:
    from server.auth.bot_flags import is_person_subject
    from server.identity.app import collection_readers

    o = _Org()

    async def lineage(org: str, namespace: str) -> list[str]:
        return o.lines[namespace]

    async def lineage_grants(org: str, places: list[str], **_: Any) -> list[Any]:
        return [g for g in o.grants if g[0] in places]

    async def members_by_group(org: str, groups: Any) -> dict[str, list[str]]:
        return {g: o.members.get(g, []) for g in groups if g.startswith("group:")}

    async def org_people_among(org: str, candidates: list[str], **_: Any) -> Any:
        o.asked.append(list(candidates))
        people = {s.lower() for _, s, _ in o.grants if is_person_subject(s)} | o.elsewhere
        return len(people), frozenset(c for c in candidates if c in people)

    monkeypatch.setattr(collection_readers, "lineage", lineage)
    monkeypatch.setattr(collection_readers.grants_repo, "lineage_grants", lineage_grants)
    monkeypatch.setattr(collection_readers.sharing, "members_by_group", members_by_group)
    monkeypatch.setattr(collection_readers.grants_repo, "org_people_among", org_people_among)
    return o


async def _widened(subject: str, place: str = "docs") -> Widened:
    from server.identity.app import collection_readers

    return (await collection_readers.widened_in("acme", [place], [subject]))[place]


async def test_an_everyone_grant_counts_every_person_granted_in_the_org(org: _Org) -> None:
    """Fails when the readers of a namespace open to `everyone` leave out a person granted
    elsewhere in the org, count a grant to someone who reads already as a reader it adds,
    or read the org's people as a list rather than ask about those the grants name."""
    org.grant("docs", "ann", "bo", "everyone")
    org.elsewhere = {"cy"}
    org.members["group:eng"] = ["user:eve", "cy"]

    async def counts(subject: str) -> tuple[int, int, frozenset[str]]:
        w = await _widened(subject)
        return w.before.count, w.after.count, w.added

    assert await counts("Bo") == (3, 3, frozenset())
    assert await counts("cy") == (3, 3, frozenset())
    assert await counts("dee") == (3, 4, frozenset({"dee"}))
    assert org.asked[-1] == ["ann", "bo", "dee"]
    # A group's member granted nowhere is one more reader; one granted elsewhere is not.
    assert await counts("group:eng") == (3, 4, frozenset({"user:eve"}))
    org.grants.pop()  # no `everyone` grant: cy, granted elsewhere, reads nothing here
    assert await counts("cy") == (2, 3, frozenset({"cy"}))


async def test_a_grant_to_everyone_adds_the_people_no_grant_on_the_place_names(
    org: _Org,
) -> None:
    """Fails when a grant to `everyone` adds no one the check after its write can find
    among the readers then, though it opens the place to people no grant there names, or
    adds someone when every person of the org reads already."""
    org.grant("docs", "ann")
    org.elsewhere = {"cy"}
    w = await _widened("everyone")
    assert (w.before.count, w.after.count, w.added) == (1, 2, frozenset({"everyone"}))
    assert w.after.reads_any(w.added) and not w.before.reads_any(w.added)
    org.elsewhere = set()
    w = await _widened("everyone")
    assert (w.after.count, w.added) == (1, frozenset())


@pytest.mark.usefixtures("public_grants_on")
async def test_a_public_grant_opens_only_the_collection_it_names(org: _Org) -> None:
    """Fails when a `public` grant on a collection above counts as opening the one under
    it, which would let any grant there add readers past its acknowledgement unchecked and
    name a public grant on its card, or when a grant whose role ranks no read counts its
    subject as a reader."""
    from server.identity.app import collection_readers
    from server.operations.base import grant_rank

    org.grant("col-top", "public", "ann", rank=grant_rank("viewer"))
    org.grant("col-leaf", "bo")
    org.grant("col-leaf", "zed", rank=0)
    leaf = await collection_readers.readers("acme", "col-leaf")
    assert (leaf.people, leaf.public) == (frozenset({"ann", "bo"}), False)
    assert (await collection_readers.readers("acme", "col-top")).public
    assert not await collection_readers.opened_publicly("acme", "col-leaf")
    assert await collection_readers.opened_publicly("acme", "col-top")
    w = await _widened("dee", "col-leaf")
    assert (w.after.public, w.after.count, w.added) == (False, 3, frozenset({"dee"}))


def test_the_renewal_hash_follows_the_new_count() -> None:
    src = _acked(3)
    assert cwa.renewal_hash(cwa.Stale(src, 3, 4)) != cwa.renewal_hash(cwa.Stale(src, 3, 5))
    stale = [cwa.Stale(replace(src, name="b"), 3, 4), cwa.Stale(src, 3, 4)]
    assert cwa.grant_hash("grants.create", "acme", "docs", "Bo", "viewer", stale) == cwa.grant_hash(
        "grants.create", "acme", "docs", "bo", "viewer", stale[::-1]
    )


async def test_a_renewal_over_mcp_is_refused_with_the_hash(
    monkeypatch: pytest.MonkeyPatch, held: list[KnowledgeSource]
) -> None:
    """Fails when a person's token over MCP, or an agent's over HTTP, renews: a renewal is
    a person's act over HTTP, as `document_rules.require_person` admits one."""
    person_over_http = cwa.document_rules.person_over_http
    _gate(monkeypatch, person=True, keeping=True)
    sha = (await _renew("bo@example.com", dry_run=True)).renewal.preview_sha256  # type: ignore[union-attr]
    monkeypatch.setattr(cwa.document_rules, "person_over_http", person_over_http)
    for actor, transport in (("human:ana", "mcp"), ("process:ana", "http")):
        monkeypatch.setattr(cwa.document_rules.provenance, "acting_actor", lambda a=actor: a)
        monkeypatch.setattr(cwa.document_rules.invocation, "call_transport", lambda t=transport: t)
        with pytest.raises(PreconditionFailedError) as refused:
            await _renew("bo@example.com", sha=sha)
        assert refused.value.extra["reason"] == "acknowledgement_stale"


# -- an assignment


async def test_an_assignment_resending_its_declaration_keeps_the_sources_state(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when a re-send of the declaration a source holds is taken as a new one: a bot
    would stamp an acknowledged source due, and a person be refused an acknowledgement
    the source already holds. A declaration of `none`, a person's act since every reader
    of the namespace then reads the source with no acknowledgement, drops it."""
    from types import SimpleNamespace

    _gate(monkeypatch, person=False, keeping=True)
    acked = _assigned(
        collection_wide_ack={"at": "2026-01-01T00:00:00+00:00", "reader_count": 3},
        upstream_rights={"value": "per_item", "at": "2026-01-01T00:00:00+00:00"},
    )
    plan = assigned_sources._Plan("wiki", acked, created=False, changed=False, held=acked)
    resent: Any = SimpleNamespace(upstream_rights="per_item", collection_wide_ack=None)
    after, registered = await assigned_sources._acknowledged(
        plan, resent, card=cwa.CardSays(), held_card=cwa.CardSays()
    )
    assert (registered.applied, after.changed, after.row.ack_due_at) == ([], False, "")
    declined: Any = SimpleNamespace(upstream_rights="none", collection_wide_ack=None)
    with pytest.raises(AuthInsufficientError) as refused:
        await assigned_sources._acknowledged(
            plan, declined, card=cwa.CardSays(), held_card=cwa.CardSays()
        )
    assert refused.value.extra["refused_action"] == "upstream_rights"
    monkeypatch.setattr(cwa.document_rules, "require_person", lambda *_a, **_k: None)
    after, registered = await assigned_sources._acknowledged(
        plan, declined, card=cwa.CardSays(), held_card=cwa.CardSays()
    )
    assert after.changed and after.row.upstream_rights["value"] == "none"
    assert not after.row.collection_wide_ack and not after.row.ack_due_at
    # Its mail still needs one: the acknowledgement stays.
    after, _ = await assigned_sources._acknowledged(
        plan, declined, card=cwa.CardSays(_HELP), held_card=cwa.CardSays(_HELP)
    )
    assert after.row.collection_wide_ack["reader_count"] == 3
    # A source a bot stored due, holding no acknowledgement, is cleared of its stamp too,
    # by the person who declares `none`.
    _gate(monkeypatch, person=True, keeping=True)
    due = _assigned(upstream_rights={"value": "per_item"}, ack_due_at="2026-02-01T00:00:00")
    plan = assigned_sources._Plan("wiki", due, created=False, changed=False, held=due)
    after, registered = await assigned_sources._acknowledged(
        plan, declined, card=cwa.CardSays(), held_card=cwa.CardSays()
    )
    assert (registered.applied, after.changed, after.row.ack_due_at) == ([], True, "")
    assert after.row.upstream_rights["value"] == "none"


# A source assigned to a worker that declares `none` and was withheld for what its card
# said, ignored access columns its worker reports reading again: its card now says
# nothing that needs the acknowledgement.
_RIGHTS_NONE = {"value": "none", "at": "2026-01-01T00:00:00+00:00"}


def _withheld_none(registry: _Registry, registrant: str = HOST) -> KnowledgeSource:
    """The source `_assign` made, declared `none` and past its deadline, managed by
    `registrant`, stored as the registry's row."""
    row = exposure.with_ack(registry.rows["notes"], ack={}, rights=_RIGHTS_NONE, due=_PAST)
    registry.rows["notes"] = replace(row, registrant_subject=registrant, created_by=registrant)
    assert cwa.withheld(registry.rows["notes"])
    return registry.rows["notes"]


def _person(**claims: Any) -> AuthInfo:
    return principal(
        "admin", subject="ana@example.com", namespaces=(HOME,), service_account=False, **claims
    )


# Callers of an assignment: whose token, and the transport it comes over.
_CALLERS = {
    "bot": (_person(act="sa:acme:helper", delegation_id="consent-1"), "http"),
    "service account": (principal("admin", subject="sa:acme:sync", namespaces=(HOME,)), "http"),
    "person over MCP": (_person(), "mcp"),
    "person over HTTP": (_person(), "http"),
}


def _over(transport: str, op: str) -> Any:
    if transport == "mcp":
        return invocation.mcp_call({}, {}, op, toolset="core")
    return invocation.http_call({}, op)


def _as_caller(auth: AuthInfo, transport: str, handler: Any, body: Any) -> Any:
    """`handler` answering `body` for `auth` over `transport`."""

    async def call() -> Any:
        request_work.begin()
        with acting_as(auth), _over(transport, "knowledge.source.worker_assign"):
            return await handler(body)

    return asyncio.run(call())


def _subject_of(auth: AuthInfo) -> str:
    with acting_as(auth):
        return caller_in(auth.org)


def test_only_a_persons_assignment_ends_a_withhold_its_card_no_longer_needs(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unchanged re-send of the assignment of a source withheld for ignored
    access columns, whose worker reports reading them again, ends the withhold for a
    caller who is no person over HTTP: a bot reading as a person, a service account, or a
    person's token over MCP. The source stays withheld, nothing is written and nothing is
    refused, as the preview states; the same re-send by a person over HTTP stores the
    source with no stamp. Driven through the assignment and its preview over the
    registry's stored row."""

    async def kept() -> bool:
        return True

    resumed: list[str] = []

    async def request_turn_after(src: KnowledgeSource) -> None:
        resumed.append(src.registrant_subject)

    monkeypatch.setattr(cwa, "keeping", kept)
    monkeypatch.setattr(source_ops, "request_turn_after", request_turn_after)
    _assign()
    preview = KnowledgeSourceWorkerAssignPreviewInput(**_body().model_dump())
    for who, (auth, transport) in _CALLERS.items():
        _withheld_none(registry, _subject_of(auth))
        written = len(registry.written)
        shown = _as_caller(
            auth, transport, assigned_sources.handle_knowledge_source_worker_assign_preview, preview
        )
        out = _as_caller(
            auth, transport, assigned_sources.handle_knowledge_source_worker_assign, _body()
        )
        stored = registry.rows["notes"]
        person = who == "person over HTTP"
        assert (shown.changed, out.changed, out.applied) == (person, person, []), who
        assert len(registry.written) == written + person, who
        assert stored.ack_due_at == ("" if person else _PAST), who
        assert cwa.withheld(stored) is not person, who
        assert shown.access_rule.acknowledgement == (None if person else "withheld"), who
    # The withhold's end asks for the full turn that sends what it kept out.
    assert resumed == ["ana@example.com"]


def test_a_redeclaration_of_none_previews_the_change_its_assignment_writes(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the preview of an assignment that declares again the `none` a source
    holds answers `changed` other than as the assignment writes. For a source withheld for
    what its card no longer says, a person over HTTP previews a change, which the
    dashboard's Edit assignment then saves, and the assignment stores the source with no
    stamp; a bot, a service account or a person's token over MCP previews none, and the
    assignment keeps the stamp and writes nothing. For a source that holds no stamp, the
    re-declaration changes nothing for any caller; for one that holds an acknowledgement
    nothing needs, every caller previews the change, and the assignment stores the source
    without it. Driven through the preview and the assignment, the stored row read back."""

    async def kept() -> bool:
        return True

    async def request_turn_after(src: KnowledgeSource) -> None:
        return None

    monkeypatch.setattr(cwa, "keeping", kept)
    monkeypatch.setattr(source_ops, "request_turn_after", request_turn_after)
    _assign()
    body = _body(upstream_rights="none")
    preview = KnowledgeSourceWorkerAssignPreviewInput(**body.model_dump())

    def redeclared(auth: AuthInfo, transport: str) -> tuple[bool, bool]:
        """The preview's `changed` and the assignment's, by `auth` over `transport`."""
        shown = _as_caller(
            auth, transport, assigned_sources.handle_knowledge_source_worker_assign_preview, preview
        )
        out = _as_caller(
            auth, transport, assigned_sources.handle_knowledge_source_worker_assign, body
        )
        assert out.applied == []
        return shown.changed, out.changed

    for who, (auth, transport) in _CALLERS.items():
        held = _withheld_none(registry, _subject_of(auth))
        written = len(registry.written)
        person = who == "person over HTTP"
        assert redeclared(auth, transport) == (person, person), who
        assert len(registry.written) == written + person, who
        assert registry.rows["notes"] == (exposure.with_ack(held, due="") if person else held), who
    for who, (auth, transport) in _CALLERS.items():
        held = exposure.with_ack(_withheld_none(registry, _subject_of(auth)), due="")
        registry.rows["notes"] = held
        written = len(registry.written)
        assert redeclared(auth, transport) == (False, False), who
        assert (registry.rows["notes"], len(registry.written)) == (held, written), who
    for who, (auth, transport) in _CALLERS.items():
        held = exposure.with_ack(
            _withheld_none(registry, _subject_of(auth)),
            ack={"at": "2026-01-01T00:00:00+00:00", "reader_count": 3},
            due="",
        )
        registry.rows["notes"] = held
        written = len(registry.written)
        assert redeclared(auth, transport) == (True, True), who
        assert len(registry.written) == written + 1, who
        assert registry.rows["notes"] == exposure.with_ack(held, ack={}), who


def test_a_bots_switch_to_mirrored_and_back_keeps_the_withhold(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bot ends the withhold of a source its card no longer needs in two
    calls: a switch to `mirrored`, where the stamp withholds nothing, that drops it, then
    a confirmed switch back to namespace access, which needs no acknowledgement and so
    stores the source as it stands. Both switches keep the stamp, and the source is
    withheld again once read collection-wide."""

    async def kept() -> bool:
        return True

    monkeypatch.setattr(cwa, "keeping", kept)
    world.mirror = MIRROR
    _assign()
    for auth in (_CALLERS["bot"][0], _CALLERS["service account"][0]):
        _withheld_none(registry, _subject_of(auth))
        narrowed = _as_caller(
            auth,
            "http",
            assigned_sources.handle_knowledge_source_worker_assign,
            _body(access="mirrored", permission_lag_bound_s=7200),
        )
        assert narrowed.switch == "narrow"
        stored = registry.rows["notes"]
        assert (stored.access, stored.ack_due_at) == (domain.MIRRORED_ACCESS, _PAST)
        assert cwa.state(stored) is None  # a mirrored source is withheld by no stamp
        registry.queue.clear()  # the narrowing's retirement of the namespace copies ran
        preview = KnowledgeSourceWorkerAssignPreviewInput(**_body(access="namespace").model_dump())
        confirmed = _as_caller(
            auth, "http", assigned_sources.handle_knowledge_source_worker_assign_preview, preview
        )
        assert confirmed.switch == "widen"
        widened = _as_caller(
            auth,
            "http",
            assigned_sources.handle_knowledge_source_worker_assign,
            _body(access="namespace", preview_sha256=confirmed.preview_sha256),
        )
        assert widened.switch == "widen"
        stored = registry.rows["notes"]
        assert (stored.access, stored.ack_due_at) == (domain.NAMESPACE_ACCESS, _PAST)
        assert cwa.withheld(stored)
        registry.queue.clear()


def test_the_access_rule_states_whether_the_source_needs_the_acknowledgement(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the source list, inspect or an assignment's preview answers
    `acknowledgement_needed` other than as the source needs the acknowledgement as it
    stands, its card counted: true for a withheld source declared `none` whose card says
    its table profile ignores the access columns, false for one whose card says it reads
    them, which the source card offers the declaration of `none` for, and None for a
    source that takes no acknowledgement or whose card the list or inspect could not read,
    since false would offer that declaration where it ends nothing."""
    from server.knowledge.store import catalog as catalog_store
    from server.knowledge.store import sources as source_store

    async def readers(org: str, namespace: str, **_: Any) -> Readers:
        return Readers(frozenset({"ann", "bo"}))

    async def declarers(org: str, namespace: str, wanted: Any, **_: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(cwa.collection_readers, "readers", readers)
    # The list and inspect read who made the declaration from the audit log.
    monkeypatch.setattr(registry, "Declaration", source_store.Declaration, raising=False)
    monkeypatch.setattr(registry, "declarers", declarers, raising=False)
    _assign()
    # What the stored card records of the table profile's access columns.
    said = {"acl_columns": ""}

    def card(source_id: str) -> Any:
        return catalog_store.card_row(
            None,
            ORG,
            HOME,
            "notes",
            source_id=source_id,
            changes=dict(said),
            actor=HOST,
            version=1,
        )

    async def shown_cards(org: str, namespace: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return {(name, source_id): card(source_id) for name, source_id in keys}

    async def cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return {(ns, key, source_id): card(source_id) for ns, key, source_id in keys}

    monkeypatch.setattr(catalog_store, "read_shown_cards", shown_cards)
    monkeypatch.setattr(catalog_store, "read_cards", cards)

    async def rules() -> list[Any]:
        with acting_as(principal("admin", subject=HOST, namespaces=(HOME,))):
            listed = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=HOME)
            )
            inspected = await source_ops.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
            )
            previewed = await assigned_sources.handle_knowledge_source_worker_assign_preview(
                KnowledgeSourceWorkerAssignPreviewInput(**_body().model_dump())
            )
        return [listed.sources[0].access_rule, inspected.access_rule, previewed.access_rule]

    def answered(acl_columns: str) -> set[tuple[Any, Any]]:
        """The acknowledgement and `acknowledgement_needed` the three answers state."""
        said["acl_columns"] = acl_columns
        return {(r.acknowledgement, r.acknowledgement_needed) for r in asyncio.run(rules())}

    held = _withheld_none(registry)
    for acl_columns, needed in (("ignore", True), ("use", False), ("", False)):
        assert answered(acl_columns) == {("withheld", needed)}, acl_columns

    async def unread(*_: Any, **__: Any) -> dict[Any, Any]:
        raise ConnectionError("cards unread")

    # A card the list and inspect cannot read: whether the source needs it is not known.
    said["acl_columns"] = "ignore"
    with monkeypatch.context() as cards_down:
        cards_down.setattr(catalog_store, "read_shown_cards", unread)
        listed, inspected, _previewed = asyncio.run(rules())
    for rule in (listed, inspected):
        assert (rule.acknowledgement, rule.acknowledgement_needed) == ("withheld", None)
    # Its stamp gone, it takes no acknowledgement.
    registry.rows["notes"] = exposure.with_ack(held, due="")
    assert answered("use") == {(None, None)}


async def test_an_assignment_adding_mail_to_a_held_source_asks_for_the_acknowledgement(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when an assignment that adds mail to a held source declared `none`, which then
    needs an acknowledgement it does not hold, is neither refused nor stored due: a
    person's call is refused once every live process keeps acknowledgements, and a bot's
    is stored due. Mail the source held already asks nothing again."""
    from types import SimpleNamespace

    held = _assigned(upstream_rights={"value": "none", "at": "2026-01-01T00:00:00+00:00"})
    plan = assigned_sources._Plan("wiki", held, created=False, changed=False, held=held)
    resent: Any = SimpleNamespace(upstream_rights=None, collection_wide_ack=None)
    _gate(monkeypatch, person=True, keeping=True)
    with pytest.raises(ValidationError) as refused:
        await assigned_sources._acknowledged(
            plan, resent, card=cwa.CardSays(_HELP), held_card=cwa.CardSays()
        )
    assert refused.value.extra["reason"] == "acknowledgement_required"
    _gate(monkeypatch, person=False, keeping=True)
    after, registered = await assigned_sources._acknowledged(
        plan, resent, card=cwa.CardSays(_HELP), held_card=cwa.CardSays()
    )
    assert after.changed and after.row.ack_due_at and not after.row.collection_wide_ack
    assert [(a.field, a.reason) for a in registered.applied] == [
        ("collection_wide_ack", "acknowledgement_due")
    ]
    _gate(monkeypatch, person=True, keeping=True)
    after, registered = await assigned_sources._acknowledged(
        plan, resent, card=cwa.CardSays(_HELP), held_card=cwa.CardSays(_HELP)
    )
    assert (registered.applied, after.changed, after.row.ack_due_at) == ([], False, "")


async def test_an_assignment_adding_a_root_asks_for_the_acknowledgement_again(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when an assignment that adds an item to an acknowledged source keeps the
    acknowledgement of the narrower source: its hash bound the roots, so a person's call
    without the new hash is refused and a bot's is stored due. One that removes an item
    asks nothing."""
    from types import SimpleNamespace

    ack = {"at": "2026-01-01T00:00:00+00:00", "reader_count": 3}
    rights = {"value": "per_item", "at": "2026-01-01T00:00:00+00:00"}
    held = _assigned(items='[{"id": "page-1"}]', collection_wide_ack=ack, upstream_rights=rights)
    assert held.worker_history is not None
    history = replace(held.worker_history, items_json='[{"id": "page-1"}, {"id": "page-2"}]')
    plan = assigned_sources._Plan(
        "wiki", replace(held, worker_history=history), created=False, changed=True, held=held
    )
    resent: Any = SimpleNamespace(upstream_rights=None, collection_wide_ack=None)
    _gate(monkeypatch, person=True, keeping=True)
    with pytest.raises(ValidationError) as refused:
        await assigned_sources._acknowledged(
            plan, resent, card=cwa.CardSays(), held_card=cwa.CardSays()
        )
    assert refused.value.extra["reason"] == "acknowledgement_required"
    _gate(monkeypatch, person=False, keeping=True)
    after, registered = await assigned_sources._acknowledged(
        plan, resent, card=cwa.CardSays(), held_card=cwa.CardSays()
    )
    assert cwa.state(after.row) == "withheld" and after.row.collection_wide_ack == ack
    assert [(a.field, a.reason) for a in registered.applied] == [
        ("collection_wide_ack", "acknowledgement_due")
    ]
    # Before every live process keeps acknowledgements: due with no deadline, the
    # acknowledgement it outgrew dropped, so the first stamp pass after the mark sets one.
    _gate(monkeypatch, person=False, keeping=False)
    after, registered = await assigned_sources._acknowledged(
        plan, resent, card=cwa.CardSays(), held_card=cwa.CardSays()
    )
    assert (after.row.collection_wide_ack, after.row.ack_due_at) == ({}, "") and after.changed
    assert cwa.state(after.row) == "ack_due" and cwa._due_unstamped(after.row, by_card=False)
    assert [(a.field, a.reason) for a in registered.applied] == [
        ("collection_wide_ack", "acknowledgement_due")
    ]
    narrower = assigned_sources._Plan("wiki", held, created=False, changed=True, held=plan.row)
    _gate(monkeypatch, person=True, keeping=True)
    after, registered = await assigned_sources._acknowledged(
        narrower, resent, card=cwa.CardSays(), held_card=cwa.CardSays()
    )
    assert (registered.applied, after.row.ack_due_at) == ([], "")


async def test_an_assignments_preview_states_the_acknowledgement_its_write_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a preview's `access_rule` states the acknowledgement the held source
    holds where the assignment stores another, as a bot's call stores it: `ok` for one
    that adds a root, or that adds the mail which needs one, which is withheld once every
    live process keeps acknowledgements and due with no deadline before that, or for one
    whose declaration of `none` drops it. An assignment that changes neither keeps
    `ok`."""
    from types import SimpleNamespace

    async def previewed(
        plan: Any, rights: str | None = None, mail: MailConfig | None = None
    ) -> Any:
        carried = assigned_sources._carried(plan)
        row = cwa.declared(carried, rights)
        shown = await assigned_sources._as_stored(
            plan, carried, row, card=cwa.CardSays(mail), held_card=cwa.CardSays()
        )
        return cwa.state(shown, by_card=mail is not None)

    async def written(plan: Any, mail: MailConfig | None = None) -> Any:
        sent: Any = SimpleNamespace(upstream_rights=None, collection_wide_ack=None)
        after, _ = await assigned_sources._acknowledged(
            plan, sent, card=cwa.CardSays(mail), held_card=cwa.CardSays()
        )
        return cwa.state(after.row, by_card=mail is not None)

    ack = {"at": "2026-01-01T00:00:00+00:00", "reader_count": 3}
    rights = {"value": "per_item", "at": "2026-01-01T00:00:00+00:00"}
    held = _assigned(items='[{"id": "page-1"}]', collection_wide_ack=ack, upstream_rights=rights)
    assert held.worker_history is not None
    history = replace(held.worker_history, items_json='[{"id": "page-1"}, {"id": "page-2"}]')
    wider = assigned_sources._Plan(
        "wiki", replace(held, worker_history=history), created=False, changed=True, held=held
    )
    assert cwa.state(assigned_sources._carried(wider)) == "ok"
    declined = _assigned(upstream_rights={"value": "none"})
    mailed = assigned_sources._Plan("wiki", declined, created=False, changed=False, held=declined)
    for keeping, due in ((True, "withheld"), (False, "ack_due")):
        _gate(monkeypatch, person=False, keeping=keeping)
        assert await previewed(wider) == due == await written(wider)
        assert await previewed(mailed, mail=_HELP) == due == await written(mailed, mail=_HELP)
    same = assigned_sources._Plan("wiki", held, created=False, changed=False, held=held)
    assert await previewed(same) == "ok"
    assert await previewed(same, "none") is None


def test_only_a_shared_page_store_source_reads_what_it_exposes_through_its_credential() -> None:
    """Fails when a source of a kind that states its items as its roots, or a page store
    source that holds no shared credential, is read through a credential for what it
    exposes, or when a kind the readers name is not one the registry declares."""
    from server.knowledge.domain import kinds

    assert all(kinds.spec(kind) is not None for kind in cwa._EXPOSURE_READERS)
    assert cwa._exposure_reader(_native()) is not None
    assert cwa._exposure_reader(_native(credential_mode="connected")) is None
    assert cwa._exposure_reader(_native("gdrive")) is None
    assert cwa._exposure_reader(_assigned()) is None


async def test_an_assignment_reads_the_held_card_when_the_call_read_no_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an assignment that sends no card field counts a held source's mail, or
    the access columns its worker reported ignored, as none, so a re-send drops the
    acknowledgement they take, or when it reads a card for a source it makes or one the
    call read already."""

    reads: list[str] = []

    async def stored_says(src: KnowledgeSource) -> cwa.CardSays:
        reads.append(src.name)
        return cwa.CardSays(_HELP, ignores_acl=True)

    monkeypatch.setattr(cwa, "stored_says", stored_says)
    held = _assigned(upstream_rights={"value": "none"})
    plan = assigned_sources._Plan("wiki", held, created=False, changed=False, held=held)
    assert await assigned_sources._held_card(plan, None) == cwa.CardSays(_HELP, True)
    assert await assigned_sources._held_card(plan, cast(Any, {"mail": ""})) == cwa.CardSays()
    stored = cast(Any, {"mail": _HELP_SALES.as_json(), "acl_columns": "ignore"})
    assert await assigned_sources._held_card(plan, stored) == cwa.CardSays(_HELP_SALES, True)
    made = assigned_sources._Plan("wiki", held, created=True, changed=True)
    assert await assigned_sources._held_card(made, None) == cwa.CardSays()
    assert reads == ["wiki"]


# -- a code host's private repositories, a table's access columns, a mapped spec

_REPO = {"type": "repository", "id": "acme/widgets", "repository": "acme/widgets"}
# A person's attestation of the source's private repositories, as an update stores it.
_ATTESTED = {
    "private_repositories_attested": {
        "at": "2026-01-01T00:00:00+00:00",
        "sha256": "0" * 64,
        "repository_ids": [7],
    }
}


def _code_host(**fields: Any) -> KnowledgeSource:
    return _native("github", items=[_REPO], **fields)


def test_a_code_host_source_needs_one_only_once_it_reads_private_repositories() -> None:
    """Fails when a code-host source that reads only public repositories, which anyone can
    open upstream, needs the acknowledgement, or one a person attested private
    repositories for does not: a private repository no attestation covers is never read.
    A due stamp a public source holds withholds it no longer."""
    caps = exposure.caps_of("github")
    public, attested = _code_host(), _code_host(kind_options=_ATTESTED)
    assert not exposure.needs_ack(public, caps) and exposure.needs_ack(attested, caps)
    assert cwa.state(public) is None and cwa.state(attested) == "ack_due"
    assert not cwa.withheld(replace(public, ack_due_at=_PAST))
    assert cwa.withheld(replace(attested, ack_due_at=_PAST))


def test_an_add_dry_run_answers_the_acknowledgement_its_private_repositories_take() -> None:
    """Fails when a code-host add's dry run whose probe found a private repository, which
    the add must attest, is judged as a source of public repositories, so the person who
    gives the statement after the check has no hash to send; or when one that found none,
    or already carries the statement, is judged otherwise than as it stands."""
    from server.knowledge.api.models_sources import (
        KnowledgeSourceProbe,
        KnowledgeSourceRepository,
    )
    from server.knowledge.app import sources as source_ops

    caps = exposure.caps_of("github")
    public = _code_host()
    found = KnowledgeSourceProbe(
        repositories=[
            KnowledgeSourceRepository(repository="acme/widgets", id=7),
            KnowledgeSourceRepository(repository="acme/secret", id=9, private=True),
        ]
    )
    judged = source_ops._as_attested(public, found)
    assert exposure.needs_ack(judged, caps)
    assert judged.kind_options["private_repositories_attested"]["repository_ids"] == [9]
    none_private = KnowledgeSourceProbe(repositories=found.repositories[:1])
    assert source_ops._as_attested(public, none_private) is public
    attested = _code_host(kind_options=_ATTESTED)
    assert source_ops._as_attested(attested, found) is attested


async def test_an_update_attesting_private_repositories_takes_the_acknowledgement(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when an update that stores the attestation on a code-host source that read
    only public repositories, which then shows its private ones to every reader of its
    collection, lands without the acknowledgement: a person's call without the dry run's
    hash is refused, a bot's is stored withheld at once, with no grace period, and named
    in `applied`, and a person's with the hash stores the acknowledgement. An update that
    leaves the source needing what it needed asks nothing, and refuses a hash."""
    from server.knowledge.app import sources as source_ops

    public, attested = _code_host(), _code_host(kind_options=_ATTESTED)
    _gate(monkeypatch, person=True, keeping=True)
    with pytest.raises(ValidationError) as refused:
        await source_ops._acknowledged_update(public, attested, None)
    assert refused.value.extra["reason"] == "acknowledgement_required"
    answer = await source_ops._update_ack_answer(public, attested)
    assert answer["reader_count"] == 3 and [r.id for r in answer["exposure"].roots] == [
        "acme/widgets"
    ]
    out = await source_ops._acknowledged_update(public, attested, answer["ack_hash"])
    assert out.acknowledged and cwa.state(out.src) == "ok" and not out.applied
    assert out.src.collection_wide_ack["reader_count"] == 3
    _gate(monkeypatch, person=False, keeping=True)
    out = await source_ops._acknowledged_update(public, attested, None)
    assert cwa.withheld(out.src) and exposure.due_at(out.src.ack_due_at) == _NOW
    assert [(a.field, a.reason) for a in out.applied] == [
        ("collection_wide_ack", "acknowledgement_due")
    ]
    assert (await source_ops._acknowledged_update(attested, attested, None)).src is attested
    assert (await source_ops._acknowledged_update(public, public, None)).src is public
    assert await source_ops._update_ack_answer(attested, attested) == {}
    with pytest.raises(BadConfigError) as nothing:
        await source_ops._acknowledged_update(attested, attested, answer["ack_hash"])
    assert nothing.value.extra["reason"] == "nothing_to_acknowledge"
    # Before every live process keeps acknowledgements: due with no deadline, from a
    # person or a bot alike, so no process withholds what an older one serves.
    for person in (True, False):
        _gate(monkeypatch, person=person, keeping=False)
        out = await source_ops._acknowledged_update(public, attested, None)
        assert not out.src.ack_due_at and not cwa.withheld(out.src)
        assert cwa.state(out.src) == "ack_due"
        assert [(a.field, a.reason) for a in out.applied] == [
            ("collection_wide_ack", "acknowledgement_due")
        ]

    # Builds that cannot be read refuse it rather than skip the acknowledgement.
    async def unread() -> bool:
        raise BackendUnavailableError("fleet unread", reason=cwa.FLEET_UNREAD, retryable=True)

    monkeypatch.setattr(cwa, "keeping", unread)
    with pytest.raises(BackendUnavailableError):
        await source_ops._acknowledged_update(public, attested, None)


async def test_an_attestation_carries_its_acknowledgement_in_its_own_call() -> None:
    """Fails when an update that attests a code-host source's private repositories with
    the acknowledgement's hash, or its dry run, is taken as the source card's Renew and
    refused for sending another change, or when such a call sends a change beside its
    items and options, or its dry run sends the hash it answers."""
    from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
    from server.knowledge.app import sources as source_ops

    key = {"org": "acme", "namespace": "docs", "name": "wiki"}
    attest = {"private_repositories_attested": True}
    for extra in ({"collection_wide_ack": "a" * 64}, {"dry_run": True}):
        sent = KnowledgeSourceUpdateInput(**key, kind_options=attest, **extra)
        assert source_ops._attesting(_code_host(), sent)
        assert await source_ops._set_acknowledgement(_code_host(), sent) is None
        source_ops._require_attestation_call(sent)
        with pytest.raises(ValidationError) as alone:
            source_ops._require_attestation_call(
                KnowledgeSourceUpdateInput(**key, kind_options=attest, mine_decisions=True, **extra)
            )
        assert alone.value.extra["reason"] == "collection_wide_ack_alone"
    # A dry run answers the hash: one that sends it too is refused, as Renew refuses it.
    with pytest.raises(ValidationError) as both:
        source_ops._require_attestation_call(
            KnowledgeSourceUpdateInput(
                **key, kind_options=attest, dry_run=True, collection_wide_ack="a" * 64
            )
        )
    assert both.value.extra["reason"] == "collection_wide_ack_alone"
    plain = KnowledgeSourceUpdateInput(**key, kind_options=attest)
    source_ops._require_attestation_call(
        KnowledgeSourceUpdateInput(**key, kind_options=attest, mine_decisions=True)
    )
    assert not source_ops._attesting(_native("gdrive"), plain)


def test_a_table_profile_that_ignores_its_access_columns_needs_one() -> None:
    """Fails when a worker source whose card records a table profile that reads none of
    its table's access columns (`acl_columns: ignore`) needs no acknowledgement, whatever
    it declares, when one whose profile honours them, or whose worker reported nothing,
    needs one for it, or when a value this build does not know is read as honouring
    them."""
    declined = _assigned(upstream_rights={"value": "none"})
    for card, needed in (
        ({"mail": "", "acl_columns": "ignore"}, True),
        ({"mail": "", "acl_columns": "later"}, True),
        ({"mail": "", "acl_columns": "use"}, False),
        ({"mail": "", "acl_columns": ""}, False),
        ({"mail": ""}, False),
        ({"mail": '{"shape": "email"}', "acl_columns": "use"}, True),
    ):
        said = exposure.card_needs_ack(card)
        assert said is needed
        assert exposure.needs_ack(declined, {}, by_card=said) is needed
        assert exposure.takes_ack(declined, {}, by_card=said) is needed
    assert not exposure.card_needs_ack(None)


async def test_the_stored_card_counts_ignored_access_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a worker source's stored card that records ignored access columns does
    not make it need the acknowledgement at a later decision (a declaration of `none`, a
    Renew), or when a card that cannot be read answers that it needs none."""
    from server.knowledge.app import catalog_admin

    card: list[Any] = [{"mail": "", "acl_columns": "ignore"}]

    async def stored_card(src: KnowledgeSource) -> Any:
        if isinstance(card[0], Exception):
            raise card[0]
        return card[0]

    monkeypatch.setattr(catalog_admin, "stored_card", stored_card)
    declined = _assigned(upstream_rights={"value": "none"})
    says = await cwa.stored_says(declined)
    assert says == cwa.CardSays(None, ignores_acl=True)
    assert says.needs and cwa.needs(declined, by_card=says.needs)
    card[0] = {"mail": "", "acl_columns": "use"}
    says = await cwa.stored_says(declined)
    assert not says.needs and not cwa.needs(declined, by_card=says.needs)
    card[0] = {"mail": _HELP.as_json(), "acl_columns": "ignore"}
    assert await cwa.stored_says(declined) == cwa.CardSays(_HELP, ignores_acl=True)
    card[0] = ConnectionError("cards unread")
    with pytest.raises(ConnectionError):
        await cwa.stored_says(declined)


async def test_a_turn_reporting_ignored_access_columns_withholds_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a table source's turn that reports its profile ignores the table's
    access columns leaves a source read collection-wide with no acknowledgement serving,
    gives it a grace period, or does not record the report on its card for later
    decisions; when an acknowledged or mirrored source, or a report that honours them over
    a card that records nothing, is stamped or written; when a report of '' rewrites a card
    that records `ignore`, so a declaration of `none` would clear the stamp unacknowledged;
    or when a card that cannot be read lets the commit land with nothing stamped. A
    progress commit of a source that needs no stamp reads no card."""
    from server.knowledge.app import catalog_admin

    card: list[Any] = [None]
    reads: list[str] = []
    rows: list[KnowledgeSource] = []
    cards: list[dict[str, Any]] = []

    async def stored_card(src: KnowledgeSource) -> Any:
        reads.append(src.name)
        if isinstance(card[0], Exception):
            raise card[0]
        return card[0]

    async def write_changes(src: KnowledgeSource, stored: Any, changes: Any) -> None:
        cards.append(dict(changes))

    async def write(row: KnowledgeSource) -> None:
        rows.append(row)

    monkeypatch.setattr(catalog_admin, "stored_card", stored_card)
    monkeypatch.setattr(catalog_admin, "write_changes", write_changes)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa.copy_freshness, "forget_due", lambda *_: None)
    _gate(monkeypatch, person=False, keeping=True)
    declined = _assigned(upstream_rights={"value": "none"})
    await cwa.table_reported(declined, "ignore", done=False)
    [row] = rows
    assert cwa.withheld(row) and exposure.due_at(row.ack_due_at) == _NOW
    assert cards == [{"acl_columns": "ignore"}]
    # A deadline ahead, as a stamp pass gives, is no grace for it either.
    rows.clear(), cards.clear()
    card[0] = {"mail": "", "acl_columns": "ignore"}
    await cwa.table_reported(replace(declined, ack_due_at=_LATER), "later", done=True)
    assert [exposure.due_at(r.ack_due_at) for r in rows] == [_NOW] and cards == []
    # Acknowledged, or stamped already: the done commit records the card alone.
    rows.clear(), reads.clear()
    card[0] = None
    acked = replace(declined, collection_wide_ack={"at": "2026-01-01T00:00:00+00:00"})
    for held in (acked, replace(declined, ack_due_at=_PAST)):
        await cwa.table_reported(held, "ignore", done=False)
        await cwa.table_reported(held, "ignore", done=True)
    assert rows == [] and reads == ["wiki", "wiki"]
    assert cards == [{"acl_columns": "ignore"}] * 2
    # Honoured over a card that records nothing: nothing stamped or written.
    cards.clear()
    await cwa.table_reported(declined, "use", done=True)
    assert rows == [] and cards == []
    # '' over a card that recorded `ignore` reports nothing: the card keeps it.
    card[0] = {"mail": "", "acl_columns": "ignore"}
    reads.clear()
    await cwa.table_reported(replace(declined, ack_due_at=_PAST), "", done=True)
    assert rows == [] and cards == [] and reads == []
    # `use` over it: the card says so now.
    await cwa.table_reported(declined, "use", done=True)
    assert rows == [] and cards == [{"acl_columns": "use"}]
    # Mirrored: each copy is read by its own list.
    cards.clear(), reads.clear()
    card[0] = None
    await cwa.table_reported(replace(declined, access=domain.MIRRORED_ACCESS), "ignore", done=False)
    assert rows == [] and cards == [] and reads == []
    # A card that cannot be read refuses the commit before any write.
    card[0] = ConnectionError("cards unread")
    with pytest.raises(ConnectionError):
        await cwa.table_reported(declined, "ignore", done=False)
    assert rows == [] and cards == []


async def test_a_turn_reporting_ignored_access_columns_waits_for_the_fleet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn's report that its table profile ignores the access columns
    withholds a source while a process that does not keep acknowledgements still serves
    it, rather than storing it due with no deadline for the stamp pass's grace, or when
    builds that cannot be read let the commit stamp or write anything."""
    from server.knowledge.app import catalog_admin

    rows: list[KnowledgeSource] = []
    cards: list[dict[str, Any]] = []

    async def stored_card(src: KnowledgeSource) -> Any:
        return None

    async def write_changes(src: KnowledgeSource, stored: Any, changes: Any) -> None:
        cards.append(dict(changes))

    async def write(row: KnowledgeSource) -> None:
        rows.append(row)

    monkeypatch.setattr(catalog_admin, "stored_card", stored_card)
    monkeypatch.setattr(catalog_admin, "write_changes", write_changes)
    monkeypatch.setattr(cwa, "_write", write)
    monkeypatch.setattr(cwa.copy_freshness, "forget_due", lambda *_: None)
    _gate(monkeypatch, person=False, keeping=False)
    declined = _assigned(upstream_rights={"value": "none"})
    await cwa.table_reported(declined, "ignore", done=False)
    # The row holds no deadline to drop, so only the card says it is due now.
    assert rows == [] and cards == [{"acl_columns": "ignore"}]
    assert cwa.state(declined, by_card=True) == "ack_due" and not cwa.withheld(declined)
    # A deadline a stamp pass gave stays: before the mark it is the grace.
    await cwa.table_reported(replace(declined, ack_due_at=_LATER), "ignore", done=False)
    assert rows == []

    async def unread() -> bool:
        raise BackendUnavailableError("fleet unread", reason=cwa.FLEET_UNREAD, retryable=True)

    rows.clear(), cards.clear()
    monkeypatch.setattr(cwa, "keeping", unread)
    with pytest.raises(BackendUnavailableError):
        await cwa.table_reported(declined, "ignore", done=True)
    assert rows == [] and cards == []


async def test_an_assignment_counts_ignored_access_columns_beside_the_mail_it_writes(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when an assignment that writes a card's mail fields drops the access columns
    its worker reported ignored (`_held_card`), so a source declaring `none` would need no
    acknowledgement once its mail is removed, or when a card that records neither makes it
    need one."""
    from types import SimpleNamespace

    declined = _assigned(upstream_rights={"value": "none"})
    plan = assigned_sources._Plan("wiki", declined, created=True, changed=True)
    card: Any = {"mail": _HELP.as_json(), "acl_columns": "ignore"}
    said = await assigned_sources._held_card(plan, card)
    assert said == cwa.CardSays(_HELP, ignores_acl=True)
    sent: Any = SimpleNamespace(upstream_rights=None, collection_wide_ack=None)
    _gate(monkeypatch, person=False, keeping=True)
    # The call removes the mail; the access columns still need the acknowledgement.
    after, registered = await assigned_sources._acknowledged(
        plan, sent, card=said._replace(mail=None), held_card=said
    )
    assert cwa.withheld(after.row)
    assert [(a.field, a.reason) for a in registered.applied] == [
        ("collection_wide_ack", "acknowledgement_due")
    ]
    after, registered = await assigned_sources._acknowledged(
        plan, sent, card=cwa.CardSays(), held_card=cwa.CardSays(said.mail)
    )
    assert not cwa.withheld(after.row) and registered.applied == []


def _mapped(reader: str = "mcp_mapped", **fields: Any) -> KnowledgeSource:
    """A source assigned to a worker running `reader`."""
    config = {
        "version": 1,
        "reader": reader,
        "ref": "acme-wiki",
        "generation": 1,
        "profile_digest": "a" * 64,
        "selection": "selected",
        "changed_since": False,
        "max_documents": 10,
        "paused": False,
    }
    raw = json.dumps({"worker_assignment": json.dumps(config)})
    history = WorkerSourceHistory("", "mcp", raw, '[{"id": "page-1"}]', "{}")
    return _native(
        "mcp",
        credential_mode="worker",
        worker_subject="sa:acme:reader",
        worker_history=history,
        **fields,
    )


def test_a_worker_source_running_a_mapped_spec_needs_one_and_declares_nothing() -> None:
    """Fails when a source assigned to a worker that reads its upstream through a mapped
    spec is asked for `upstream_rights`, or needs the acknowledgement only when it
    declares `per_item`: the spec's upstream keeps per-item rights its copies read
    collection-wide show to every reader. One that declared `none` before is due with no
    deadline, which the stamp pass's grace sets. A table source still declares."""
    for reader in ("mcp_mapped", "http_mapped"):
        src = _mapped(reader)
        assert exposure.needs_ack(src, {}) and not exposure.needs_declaration(src)
        declared = _mapped(reader, upstream_rights={"value": "none"})
        assert exposure.needs_ack(declared, {}) and not cwa.withheld(declared)
        assert cwa.state(src) == "ack_due" and cwa._due_unstamped(declared, by_card=False)
        assert not exposure.needs_ack(_mapped(reader, access=domain.MIRRORED_ACCESS), {})
    table = _mapped("table")
    assert exposure.needs_declaration(table) and not exposure.needs_ack(table, {})
    assert exposure.needs_declaration(_assigned())


async def test_a_mapped_spec_takes_no_upstream_rights(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when an assignment of a mapped spec stores the `upstream_rights` it sends, or
    does not name it ignored in `applied`, when a person's call without the hash is
    refused for a declaration rather than the acknowledgement, or when an update sends
    one to such a source unrefused."""
    from types import SimpleNamespace

    made = assigned_sources._Plan("wiki", _mapped(), created=True, changed=True)
    sent: Any = SimpleNamespace(upstream_rights="none", collection_wide_ack=None)
    _gate(monkeypatch, person=False, keeping=True)
    after, registered = await assigned_sources._acknowledged(
        made, sent, card=cwa.CardSays(), held_card=cwa.CardSays()
    )
    assert after.row.upstream_rights == {} and cwa.withheld(after.row)
    assert [(a.field, a.requested, a.reason) for a in registered.applied] == [
        ("upstream_rights", "none", "mapped_spec"),
        ("collection_wide_ack", None, "acknowledgement_due"),
    ]
    _gate(monkeypatch, person=True, keeping=True)
    with pytest.raises(ValidationError) as refused:
        await assigned_sources._acknowledged(
            made, sent, card=cwa.CardSays(), held_card=cwa.CardSays()
        )
    assert refused.value.extra["reason"] == "acknowledgement_required"
    assert cwa.declared(_mapped(), "per_item") == _mapped()
    with pytest.raises(BadConfigError) as rights:
        cwa.require_rights_target(_mapped(), "none")
    assert rights.value.extra["reason"] == "upstream_rights"
    cwa.require_rights_target(_mapped("table"), "none")


async def test_an_assignment_adding_a_mailbox_asks_for_the_acknowledgement_again(
    monkeypatch: pytest.MonkeyPatch, readers: list[int]
) -> None:
    """Fails when an assignment that adds a mailbox to an acknowledged mail source keeps
    the acknowledgement given for fewer mailboxes: its hash bound them, so a person's call
    without the new hash is refused and a bot's is stored withheld once every live process
    keeps acknowledgements, due with no deadline and the acknowledgement dropped before
    that, as a preview states. One that removes a mailbox asks nothing."""
    from types import SimpleNamespace

    ack = {"at": "2026-01-01T00:00:00+00:00", "reader_count": 3}
    rights = {"value": "none", "at": "2026-01-01T00:00:00+00:00"}
    held = _assigned(collection_wide_ack=ack, upstream_rights=rights)
    plan = assigned_sources._Plan("wiki", held, created=False, changed=False, held=held)
    resent: Any = SimpleNamespace(upstream_rights=None, collection_wide_ack=None)
    _gate(monkeypatch, person=True, keeping=True)
    with pytest.raises(ValidationError) as refused:
        await assigned_sources._acknowledged(
            plan, resent, card=cwa.CardSays(_HELP_SALES), held_card=cwa.CardSays(_HELP)
        )
    assert refused.value.extra["reason"] == "acknowledgement_required"
    _gate(monkeypatch, person=False, keeping=True)
    after, registered = await assigned_sources._acknowledged(
        plan, resent, card=cwa.CardSays(_HELP_SALES), held_card=cwa.CardSays(_HELP)
    )
    assert cwa.state(after.row, by_card=True) == "withheld" and after.row.collection_wide_ack == ack
    assert [(a.field, a.reason) for a in registered.applied] == [
        ("collection_wide_ack", "acknowledgement_due")
    ]
    row = assigned_sources._carried(plan)
    stored = await assigned_sources._as_stored(
        plan, row, row, card=cwa.CardSays(_HELP_SALES), held_card=cwa.CardSays(_HELP)
    )
    assert cwa.state(stored, by_card=True) == "withheld"
    _gate(monkeypatch, person=False, keeping=False)
    after, _ = await assigned_sources._acknowledged(
        plan, resent, card=cwa.CardSays(_HELP_SALES), held_card=cwa.CardSays(_HELP)
    )
    assert (after.row.collection_wide_ack, after.row.ack_due_at) == ({}, "")
    assert cwa.state(after.row, by_card=True) == "ack_due"
    stored = await assigned_sources._as_stored(
        plan, row, row, card=cwa.CardSays(_HELP_SALES), held_card=cwa.CardSays(_HELP)
    )
    assert cwa.state(stored, by_card=True) == "ack_due"
    _gate(monkeypatch, person=True, keeping=True)
    after, registered = await assigned_sources._acknowledged(
        plan, resent, card=cwa.CardSays(_HELP), held_card=cwa.CardSays(_HELP_SALES)
    )
    assert (registered.applied, after.row.ack_due_at) == ([], "")
    stored = await assigned_sources._as_stored(
        plan, row, row, card=cwa.CardSays(_HELP), held_card=cwa.CardSays(_HELP_SALES)
    )
    assert cwa.state(stored, by_card=True) == "ok"


async def test_a_card_write_adding_a_mailbox_withholds_the_source_until_renewed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a card edit that adds a mailbox to an acknowledged mail source leaves the
    acknowledgement standing for what it no longer covers: once every live process keeps
    acknowledgements the source is withheld until a person renews it, and before that it
    is due with no deadline and the acknowledgement dropped. Fails too when one that
    removes a mailbox, or adds one to a source holding no acknowledgement, writes the
    source, or when a stamp answers no `applied` entry for the update to report."""
    written: list[KnowledgeSource] = []

    async def write(row: KnowledgeSource) -> None:
        written.append(row)

    monkeypatch.setattr(cwa, "_write", write)
    _gate(monkeypatch, person=False, keeping=True)
    ack = {"at": "2026-01-01T00:00:00+00:00", "reader_count": 3}
    acked = _assigned(collection_wide_ack=ack, upstream_rights={"value": "none"})
    assert await cwa.stamp_mailboxes(acked, _HELP_SALES, _HELP) == []
    unacked = _assigned(upstream_rights={"value": "none"})
    assert await cwa.stamp_mailboxes(unacked, _HELP, _HELP_SALES) == []
    assert written == []
    [applied] = await cwa.stamp_mailboxes(acked, _HELP, _HELP_SALES)
    assert (applied.field, applied.reason) == ("collection_wide_ack", "acknowledgement_due")
    [row] = written
    assert cwa.state(row, by_card=True) == "withheld" and row.collection_wide_ack == ack
    _gate(monkeypatch, person=False, keeping=False)
    await cwa.stamp_mailboxes(acked, _HELP, _HELP_SALES)
    _, row = written
    assert (row.collection_wide_ack, row.ack_due_at) == ({}, "")
    assert cwa.state(row, by_card=True) == "ack_due"


def test_a_mail_sources_exposure_names_each_mailbox_with_its_members_and_threads() -> None:
    """Fails when a mail source's acknowledgement leaves out a mailbox, shows a member count
    from a listing that did not finish or none from one that did, counts its threads under
    another mailbox, or hashes the same for a source naming another mailbox: the hash
    binds the mailboxes, so adding one asks for the acknowledgement again."""
    help_box, sales_box = _HELP_SALES.mailboxes
    entries = {
        help_box: {"members_sha256": "a" * 64, "members_n": 12, "complete": True},
        sales_box: {"members_sha256": "b" * 64, "members_n": 4, "complete": False},
    }
    found = exposure.mailbox_exposure(_HELP_SALES.mailboxes, entries, {help_box: 30})
    assert [(r.id, r.kind, r.members, r.items) for r in found.roots] == [
        (help_box, "mailbox", 12, 30),
        (sales_box, "mailbox", None, 0),
    ]
    assert (found.counted, found.complete, found.more_roots) == (30, True, 0)
    shown = cwa.wire_exposure(found)
    assert [(r.id, r.members, r.items) for r in shown.roots] == [
        (help_box, 12, 30),
        (sales_box, None, 0),
    ]
    assert exposure.summary(found)["roots"][0]["members"] == 12
    uncounted = exposure.mailbox_exposure(_HELP_SALES.mailboxes, {}, None)
    assert [(r.members, r.items) for r in uncounted.roots] == [(None, None), (None, None)]
    # Counts are shown, not hashed; the mailboxes are.
    assert exposure.ack_hash(found, 3) == exposure.ack_hash(uncounted, 3)
    fewer = exposure.mailbox_exposure(_HELP.mailboxes, entries, {help_box: 30})
    assert exposure.ack_hash(fewer, 3) != exposure.ack_hash(found, 3)


def test_a_mail_sources_threads_that_name_no_mailbox_it_names_are_counted_under_none() -> None:
    """Fails when a thread the source holds is left out of what its acknowledgement counts:
    one whose copy names no mailbox (received only by Bcc or through an alias) or names a
    mailbox the card no longer names is read collection-wide as any other."""
    help_box, sales_box = _HELP_SALES.mailboxes
    threads = {help_box: 30, "": 4, "gone@example.com": 2}
    found = exposure.mailbox_exposure(_HELP_SALES.mailboxes, {}, threads)
    assert [(r.id, r.items) for r in found.roots] == [(help_box, 30), (sales_box, 0)]
    assert (found.other, found.counted, found.complete) == (6, 36, True)
    shown = cwa.wire_exposure(found)
    assert (shown.other, shown.counted) == (6, 36)
    assert exposure.summary(found)["other"] == 6
