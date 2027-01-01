"""A grant of a collection to `public` (`public_grant`): refused unless the collection may
be opened and its caller may open it; a dry run that records what it counts and grants
nothing; and a confirm that grants only with the hash of its caller's own dry run, with
the dry run's counts and the counts taken again. Fake stores."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError as ModelInvalid

from server.auth import authz, machines, namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets
from server.core import grant_cache, public_grants
from server.core.ch import decision_reads_var, sequential_reads_active
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import GrantChange, Withheld
from server.identity.api.models_grants import (
    FEEDING_SOURCES_MAX,
    GrantsCreateInput,
    GrantsCreateOutput,
    PublicGrantOpened,
)
from server.identity.api.ops_grants import _public_person_fields
from server.identity.app import grants, namespace_classification, public_grant
from server.identity.app.grants import Granted
from server.identity.domain.read_scope import ReadFilters
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.identity.store import public_previews
from server.identity.store.public_previews import PREVIEW_EVENT
from server.knowledge.api.models_sources import KnowledgeSourceSync
from server.memory.app import labels
from server.memory.app.search import pg_validation
from server.observability import audit
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_call, mcp_op
from tests.unit.ch_fake import RecordingCH

ORG, COL = "acme", "col-launch"
ANA, BO = "human:ana", "human:bo"
GRANTED_AT = datetime(2026, 3, 2, 9, 30)
# A token's read scope bounded to its own user's rows.
OWN_USER = ReadFilters(scope="own_user", user_id="ana", session_id=None)


class World:
    """The collection and its caller, as the fakes answer them, and what the calls did."""

    def __init__(self) -> None:
        self.actor = ANA
        self.org_admin = True
        # Whether the caller holds an admin grant on the collection, as the gate reads it
        # without an org admin's access administration.
        self.collection_admin = True
        # Each such gate check: (role, namespace, the flags it was asked with).
        self.gate_asks: list[tuple[Role, str, dict[str, Any]]] = []
        self.restricted = False
        # The collection's classification as its directory row stores it.
        self.classification = "standard"
        self.fleet = True
        # The org's public grants switch: on, off, or None where its read fails.
        self.public_on: bool | None = True
        self.items, self.memories, self.records, self.shadow = 3, 2, 1, 0
        # The collection's documents that carry no removal entry, of `items`.
        self.bare = 2
        self.grants: list[dict[str, Any]] = [{"subject": "group:eng", "role": "writer"}]
        # The removal entries the grant lapses, as (`<target>:<holder>`, rule).
        self.lapsing: list[tuple[str, str]] = []
        self.default_label: tuple[str, ...] = ()
        self.audit: list[dict[str, Any]] = []
        self.stored: list[tuple[GrantsCreateInput, bool]] = []
        self.claims: list[tuple[str, str]] = []
        self.in_claim = False
        # Each read of the stored classification: (inside the claim, read sequentially).
        self.classified: list[tuple[bool, bool]] = []
        # Reads of what the grant lapses, and of the collection's counts.
        self.lapse_reads = 0
        self.counted = 0
        # Each read of the collection's grants: (inside the claim, a decision read).
        self.grant_reads: list[tuple[bool, bool]] = []
        # Each read of the entries the grant lapses alone, whether past the caches.
        self.lapse_stored: list[bool] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def is_restricted(org: str, namespace: str) -> bool:
        return w.restricted

    async def fleet_at(ch: Any, migration: int) -> bool:
        return w.fleet

    async def switch(org: str) -> bool:
        if w.public_on is None:
            raise RuntimeError("ClickHouse client not connected")
        return w.public_on

    async def check_authorized(
        auth: Any, role: Role, org: str, namespace: str, **flags: Any
    ) -> None:
        w.gate_asks.append((role, namespace, flags))
        if not w.collection_admin:
            raise PermissionError(f"principal 'ana' cannot access the collection {namespace!r}")

    @asynccontextmanager
    async def account_change(org: str, namespace: str) -> AsyncIterator[None]:
        w.claims.append((org, namespace))
        w.in_claim = True
        try:
            yield
        finally:
            w.in_claim = False

    async def classifications(org: str, namespaces: list[str], *, ch: Any = None) -> dict[str, str]:
        w.classified.append((w.in_claim, sequential_reads_active()))
        return dict.fromkeys(namespaces, w.classification)

    def lapsed(change: GrantChange) -> tuple[list[Withheld], bool]:
        assert change == GrantChange("grant", COL, subject="public")
        w.lapse_reads += 1
        return [Withheld(e.split(":")[0], 4, True, {rule: 4}) for e, rule in w.lapsing], False

    async def lapse_preview(org: str, change: GrantChange) -> tuple[list[Withheld], bool]:
        return lapsed(change)

    async def lapse_entries(org: str, change: GrantChange) -> list[tuple[str, str]]:
        w.lapse_reads += 1
        w.lapse_stored.append(grant_cache._stored.get() is not None)
        return list(w.lapsing)

    async def lapse_decision(
        org: str, change: GrantChange
    ) -> tuple[list[tuple[str, str]], tuple[list[Withheld], bool]]:
        return list(w.lapsing), lapsed(change)

    async def stored_settings(org: str, namespace: str) -> NamespaceLabelFacts:
        return NamespaceLabelFacts(default_label=w.default_label)

    async def active_on(org: str, namespace: str) -> list[dict[str, Any]]:
        w.grant_reads.append((w.in_claim, decision_reads_var.get()))
        return list(w.grants)

    async def source_syncs(org: str, namespace: str) -> list[Any]:
        return []

    @asynccontextmanager
    async def published_reads(
        org: str, names: Sequence[str], *_: Any, **_kw: object
    ) -> AsyncIterator[None]:
        yield

    async def memory_tally(org: str, namespace: str, *, stored_only: bool) -> tuple[int, None]:
        # The collection's own rows: its shadow's are counted apart.
        assert stored_only
        w.counted += 1
        return w.memories, None

    async def record_tally(org: str, namespace: str) -> tuple[int, None]:
        return w.records, None

    async def own_document_counts(org: str, namespace: str) -> tuple[int, int]:
        return w.items, w.bare

    async def shadow_rows_withheld(org: str, namespace: str) -> int:
        return w.shadow

    async def emit_strict(event_type: str, **row: Any) -> str:
        # Stored as the audit table holds it: the subject as JSON text.
        w.audit.append({"event_type": event_type, **row, "subject": json.dumps(row["subject"])})
        return "0" * 64

    async def recorded(
        org: str, namespace: str, preview_sha256: str, actor: str, *, ch: Any = None
    ) -> dict[str, Any] | None:
        # As `_RECORDED` filters: the caller's own record on the collection with the hash,
        # keyed as the record holds it.
        for row in reversed(w.audit):
            subject = json.loads(row["subject"])
            key = (row["event_type"], row["org"], row["namespace"], row["actor"])
            if key == (PREVIEW_EVENT, org, namespace, actor) and (
                subject["preview_hmac"] == public_previews.keyed(preview_sha256)
            ):
                return subject
        return None

    async def store_grant(
        input: GrantsCreateInput, *_: Any, public_grant: bool = False, **__: Any
    ) -> Granted:
        w.stored.append((input, public_grant))
        return Granted(GRANTED_AT, input.subject, [], input.expires_at)

    monkeypatch.setattr(namespace_classification, "is_restricted", is_restricted)
    monkeypatch.setattr(public_grant, "current_auth", lambda: object())
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: w.org_admin)
    monkeypatch.setattr(authz, "check_authorized", check_authorized)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(public_grants, "_enabled", switch)
    monkeypatch.setattr(public_grant, "get_client", lambda: None)
    monkeypatch.setattr(public_grant, "writer_actor", lambda: w.actor)
    monkeypatch.setattr(public_grant, "account_change", account_change)
    monkeypatch.setattr(namespaces_repo, "classifications", classifications)
    monkeypatch.setattr(namespace_labels, "lapse_preview", lapse_preview)
    monkeypatch.setattr(namespace_labels, "lapse_entries", lapse_entries)
    monkeypatch.setattr(namespace_labels, "lapse_decision", lapse_decision)
    monkeypatch.setattr(namespace_labels, "stored_settings", stored_settings)
    monkeypatch.setattr(grants_repo, "active_on", active_on)
    monkeypatch.setattr(public_grant, "source_syncs", source_syncs)
    monkeypatch.setattr(pg_validation, "published_reads", published_reads)
    monkeypatch.setattr(public_grant, "memory_tally", memory_tally)
    monkeypatch.setattr(public_grant, "record_tally", record_tally)
    monkeypatch.setattr(public_grant, "own_document_counts", own_document_counts)
    monkeypatch.setattr(public_grant, "shadow_rows_withheld", shadow_rows_withheld)
    monkeypatch.setattr(audit, "emit_strict", emit_strict)
    monkeypatch.setattr(public_previews, "recorded", recorded)
    monkeypatch.setattr(public_grant, "store_grant", store_grant)
    return w


def _ask(subject: str = "public", **fields: Any) -> GrantsCreateInput:
    return GrantsCreateInput(org=ORG, namespace=COL, subject=subject, role="viewer", **fields)


async def _dry_run(subject: str = "public") -> str:
    out = await grants.handle_grants_create(_ask(subject, dry_run=True))
    assert out.preview is not None
    return out.preview.preview_sha256


def _reason(e: pytest.ExceptionInfo[LoomServerError]) -> Any:
    return e.value.to_detail().get("reason")


async def test_a_dry_run_grants_nothing_and_writes_one_record(world: World) -> None:
    """Fails when a dry run stores a grant, or writes other than one record of its own
    with what it answers as opened, under its caller; it holds no claim."""
    world.lapsing = [("t1:col-launch#0", "public")]
    out = await grants.handle_grants_create(_ask(" Public ", dry_run=True))
    assert (out.granted, out.granted_at, out.subject, out.role) == (False, None, "public", "viewer")
    assert out.preview is not None
    assert (out.preview.items_readable, out.preview.items_without_removals) == (3, 2)
    assert out.preview.rows_readable == 3
    assert [(t.namespace, t.by_rule) for t in out.preview.lapsed_withheld] == [
        ("t1", {"public": 4})
    ]
    assert (world.stored, world.claims, world.lapse_reads) == ([], [], 1)
    (row,) = world.audit
    assert (row["event_type"], row["org"], row["namespace"], row["actor"]) == (
        "grants.public_preview",
        ORG,
        COL,
        ANA,
    )
    subject = json.loads(row["subject"])
    assert subject["preview_hmac"] == public_previews.keyed(out.preview.preview_sha256)
    assert PublicGrantOpened.model_validate(subject["counts"]) == PublicGrantOpened(
        **out.preview.model_dump(include=set(PublicGrantOpened.model_fields))
    )


async def test_a_grant_without_its_hash_answers_a_dry_run(world: World) -> None:
    out = await grants.handle_grants_create(_ask())
    assert (out.granted, out.preview is not None, world.stored) == (False, True, [])
    assert len(world.audit) == 1


@pytest.mark.parametrize("sent", ["A" * 64, "a" * 63, "g" * 64, " " + "a" * 63])
def test_a_hash_that_is_not_lower_case_hex_names_the_field(sent: str) -> None:
    """Fails when a malformed `preview_sha256` reaches the handler, where it would cost a
    decision read of the audit log and answer `preview_required`, instead of a 422 that
    names the field."""
    with pytest.raises(ModelInvalid) as e:
        _ask(preview_sha256=sent)
    assert [err["loc"] for err in e.value.errors()] == [("preview_sha256",)]
    assert _ask(preview_sha256="").preview_sha256 == ""


async def test_the_hash_ignores_counts_and_follows_grants_labels_and_lapsing_entries(
    world: World,
) -> None:
    """Fails when a document synced between the dry run and its confirm refuses the
    confirm, or when a new grant on the collection, a newly lapsing removal entry or a new
    default label leaves the hash as it was."""
    first = await _dry_run()
    world.items, world.memories, world.shadow = 1003, 40, 7
    assert await _dry_run() == first
    world.grants.append({"subject": "user:bo@example.com", "role": "viewer"})
    second = await _dry_run()
    world.lapsing.append(("t1:col-launch#0", "public"))
    third = await _dry_run()
    world.default_label = ("team",)
    fourth = await _dry_run()
    assert len({first, second, third, fourth}) == 4


async def test_a_confirm_grants_with_both_counts(world: World) -> None:
    """Fails when the confirm stores the grant other than as a public grant of viewer, or
    answers other than the counts its caller's dry run saw and those taken again, or
    reads the stored classification, or the grants its hash covers, outside its
    collection's account claim or other than as a decision read, or reads what the grant
    lapses from this process's caches, which another replica's change reaches only at
    the next watermark poll."""
    h = await _dry_run()
    world.items, world.bare = 1003, 1002
    out = await grants.handle_grants_create(_ask(preview_sha256=h))
    assert (out.granted, out.granted_at, out.preview) == (True, GRANTED_AT, None)
    assert out.previewed is not None and out.applied is not None
    assert (out.previewed.items_without_removals, out.applied.items_without_removals) == (2, 1002)
    assert out.applied.items_readable == 1003
    ((stored, flag),) = world.stored
    assert (stored.subject, stored.role, flag) == ("public", "viewer", True)
    assert len(world.audit) == 1  # the confirm writes no record of its own
    assert (world.claims, world.classified) == ([(ORG, COL)], [(True, True)])
    assert world.grant_reads == [(False, False), (True, True)]
    assert world.lapse_stored == [True]


async def test_a_failed_count_stops_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a count that raises leaves the others running once the dry run has
    failed: they would hold connections past the published-reads block they began in."""
    stopped: list[str] = []

    async def still_counting(org: str, namespace: str, *, stored_only: bool) -> tuple[int, None]:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(namespace)
        return 0, None

    async def unread(org: str, namespace: str) -> tuple[int, int]:
        await asyncio.sleep(0)
        raise BackendUnavailableError("documents could not be counted")

    monkeypatch.setattr(public_grant, "memory_tally", still_counting)
    monkeypatch.setattr(public_grant, "own_document_counts", unread)
    with pytest.raises(BackendUnavailableError):
        await grants.handle_grants_create(_ask(dry_run=True))
    assert (stopped, world.audit) == ([COL], [])


async def test_a_change_while_the_dry_run_counts_refuses_its_confirm(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a dry run hashes after it counts: a grant that lands while the counts
    run would then stand under the hash recorded beside counts taken before it, and the
    confirm would grant on them."""
    landed = False

    async def memory_tally(org: str, namespace: str, *, stored_only: bool) -> tuple[int, None]:
        nonlocal landed
        if not landed:
            landed = True
            world.grants.append({"subject": "everyone", "role": "viewer"})
        return world.memories, None

    monkeypatch.setattr(public_grant, "memory_tally", memory_tally)
    h = await _dry_run()
    with pytest.raises(PreconditionFailedError) as e:
        await grants.handle_grants_create(_ask(preview_sha256=h))
    assert (e.value.status_code, _reason(e)) == (409, "preview_changed")
    assert world.stored == []


async def test_a_restriction_stored_before_the_confirm_refuses_it(world: World) -> None:
    """Fails when a confirm grants a collection whose directory row says restricted while
    this process's classification snapshot does not yet."""
    h = await _dry_run()
    world.classification = "restricted"
    with pytest.raises(ValidationError) as e:
        await grants.handle_grants_create(_ask(preview_sha256=h))
    assert (e.value.status_code, _reason(e)) == (422, "public_grant_restricted")
    assert world.stored == [] and world.classified == [(True, True)]


async def test_a_changed_collection_refuses_the_confirm(world: World) -> None:
    h = await _dry_run()
    world.grants.append({"subject": "everyone", "role": "viewer"})
    with pytest.raises(PreconditionFailedError) as e:
        await grants.handle_grants_create(_ask(preview_sha256=h))
    assert (e.value.status_code, _reason(e)) == (409, "preview_changed")
    assert world.stored == []


async def test_a_confirm_without_a_dry_run_of_its_caller_is_refused(world: World) -> None:
    """Fails when a confirm grants with a hash no dry run of its caller recorded: a hash
    computed elsewhere, or another admin's dry run; or when it counts the collection
    before it finds no record."""
    h = await public_grant.public_grant_hash(ORG, COL)
    with pytest.raises(PreconditionFailedError) as e:
        await grants.handle_grants_create(_ask(preview_sha256=h))
    assert (e.value.status_code, _reason(e)) == (409, "preview_required")
    assert (world.counted, world.claims) == (0, [])
    world.actor = BO
    assert await _dry_run() == h
    world.actor = ANA
    with pytest.raises(PreconditionFailedError) as e:
        await grants.handle_grants_create(_ask(preview_sha256=h))
    assert _reason(e) == "preview_required"
    assert world.stored == []


async def test_a_record_that_does_not_read_as_counts_is_no_dry_run(world: World) -> None:
    h = await _dry_run()
    keyed = public_previews.keyed(h)
    world.audit[0]["subject"] = json.dumps({"preview_hmac": keyed, "counts": {"items": "x"}})
    with pytest.raises(PreconditionFailedError) as e:
        await grants.handle_grants_create(_ask(preview_sha256=h))
    assert _reason(e) == "preview_required"


@pytest.mark.parametrize(
    ("change", "error", "status", "reason"),
    [
        ({"role": "writer"}, ValidationError, 422, "public_grant_role"),
        ({"field_classes": ["contact"]}, ValidationError, 422, "public_grant_field_classes"),
        ({"restricted": True}, ValidationError, 422, "public_grant_restricted"),
        ({"org_admin": False}, AuthInsufficientError, 403, "public_grant_admin"),
        ({"public_on": False}, AuthInsufficientError, 403, "public_grants_off"),
        ({"public_on": None}, BackendUnavailableError, 503, None),
        ({"fleet": False}, OverloadedError, 503, "rollout_incomplete"),
    ],
)
async def test_a_grant_the_caller_may_not_make_is_refused_before_its_dry_run(
    world: World, change: dict[str, Any], error: type[LoomServerError], status: int, reason: str
) -> None:
    """Fails when a grant to public of more than viewer, one that lists a field class, one
    of a restricted collection, by an admin of the collection who is not an org admin,
    while the org's public grants are off or their switch cannot be read, or while a live
    replica does not read public grants answers anything but its refusal, or records a dry
    run."""
    role = change.pop("role", "viewer")
    classes = change.pop("field_classes", None)
    for name, value in change.items():
        setattr(world, name, value)
    asked = GrantsCreateInput(
        org=ORG, namespace=COL, subject="public", role=role, field_classes=classes, dry_run=True
    )
    with pytest.raises(error) as e:
        await grants.handle_grants_create(asked)
    assert (e.value.status_code, _reason(e)) == (status, reason)
    if reason == "rollout_incomplete":
        assert e.value.to_detail()["retry_after_s"] == 30
    assert (world.audit, world.stored) == ([], [])


@pytest.mark.parametrize(
    ("change", "error", "status", "reason"),
    [
        ({"collection_admin": False}, AuthInsufficientError, 403, None),
        ({"restricted": True}, ValidationError, 422, "public_grant_restricted"),
        ({"org_admin": False}, AuthInsufficientError, 403, "public_grant_admin"),
        ({"role": "writer"}, ValidationError, 422, "public_grant_role"),
        ({"field_classes": ["contact"]}, ValidationError, 422, "public_grant_field_classes"),
    ],
)
async def test_the_switch_is_asked_only_of_an_admin_who_may_open_the_collection(
    world: World, change: dict[str, Any], error: type[LoomServerError], status: int, reason: str
) -> None:
    """Fails when a caller who is not the collection's admin, a restricted collection, an
    admin who is not an org admin, or a grant of more than viewer or with a field class is
    answered `public_grants_off` while the org's public grants are off: that would tell a
    caller answered as for a missing collection the org's switch, and hide the refusal
    that stands whatever the switch says."""
    world.public_on = False
    fields = {
        "role": change.pop("role", "viewer"),
        "field_classes": change.pop("field_classes", None),
    }
    for name, value in change.items():
        setattr(world, name, value)
    for step in ({"dry_run": True}, {"preview_sha256": "a" * 64}):
        asked = GrantsCreateInput(org=ORG, namespace=COL, subject="public", **fields, **step)
        with pytest.raises(error) as e:
            await grants.handle_grants_create(asked)
        assert (e.value.status_code, _reason(e)) == (status, reason)
    assert (world.audit, world.stored, world.lapse_reads) == ([], [], 0)


async def test_a_dry_run_taken_while_on_confirms_only_while_on(world: World) -> None:
    """Fails when a confirm grants while the org's public grants are off, though its dry
    run was taken while they were on, or when turning them on again does not let it
    grant."""
    h = await _dry_run()
    world.public_on = False
    with pytest.raises(AuthInsufficientError) as e:
        await grants.handle_grants_create(_ask(preview_sha256=h))
    assert _reason(e) == "public_grants_off"
    assert world.stored == []
    world.public_on = True
    out = await grants.handle_grants_create(_ask(preview_sha256=h))
    assert out.granted
    assert [(i.subject, flag) for i, flag in world.stored] == [("public", True)]


async def test_an_org_admin_without_its_own_admin_grant_is_refused_before_any_read(
    world: World,
) -> None:
    """Fails when an org admin, whom the gate admits on every shared collection as it
    administers access, gets past the gate asked without that flag with no admin role on
    the collection: its dry run would count what the collection holds. The refusal comes
    before the classification is read, so a restricted collection answers the same."""
    world.collection_admin, world.restricted = False, True
    with pytest.raises(AuthInsufficientError) as e:
        await grants.handle_grants_create(_ask(dry_run=True))
    assert (e.value.status_code, _reason(e)) == (403, None)
    assert f"cannot access the collection {COL!r}" in str(e.value)
    assert world.gate_asks == [(Role.ADMIN, COL, {})]
    assert (world.audit, world.stored, world.lapse_reads) == ([], [], 0)


@pytest.mark.parametrize("namespace", ["team", "col-me-ana"])
async def test_only_a_shared_collection_is_granted_to_public(world: World, namespace: str) -> None:
    asked = GrantsCreateInput(org=ORG, namespace=namespace, subject="public", role="viewer")
    with pytest.raises(ValidationError, match="shared collections only"):
        await grants.handle_grants_create(asked)
    assert world.audit == []


async def test_a_grants_only_bot_never_grants_public(world: World) -> None:
    """Fails when the grants-only rule, which admits person subjects alone, is passed by a
    grant to public, its dry run or its confirm, whatever the bot's maximum role."""
    from server.auth.bot_flags import BotFlags
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    bot = AuthInfo(
        subject="sa:granter",
        org=ORG,
        namespaces=(COL,),
        roles=(),
        ns_roles=((COL, "admin"),),
        is_service_account=True,
        bot_flags=BotFlags(grants_only=True, grants_only_max_role=Role.WRITER),
    )
    set_current_auth(bot)
    try:
        for asked in (_ask(dry_run=True), _ask(preview_sha256="a" * 64)):
            with pytest.raises(AuthInsufficientError) as e:
                await grants.handle_grants_create(asked)
            assert (e.value.status_code, _reason(e)) == (403, "grants_only")
    finally:
        set_current_auth(None)
    assert (world.audit, world.stored, world.claims) == ([], [], [])


async def test_a_grant_to_public_by_another_path_is_still_refused(world: World) -> None:
    """Fails when `create_grant`, or `store_grant` with no public flag as an accepted
    invitation and an agent share call it, writes a grant to public."""
    with pytest.raises(ValidationError) as e:
        await grants.create_grant(_ask())
    assert _reason(e) == "public_reserved"
    with pytest.raises(ValidationError) as e:
        await grants.store_grant(_ask())
    assert _reason(e) == "public_reserved"
    assert world.stored == []


async def test_a_grant_to_another_subject_previews_only_its_renewal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a dry run of a grant to a subject other than public writes the grant or
    answers a public preview, or when a hash sent with a grant that renews nothing (another
    renewal landed since its dry run) refuses the grant."""
    from server.knowledge.app import collection_wide_ack

    written: list[GrantsCreateInput] = []

    async def create_grant(input: GrantsCreateInput, *_: Any, **__: Any) -> GrantsCreateOutput:
        written.append(input)
        return GrantsCreateOutput(
            org=input.org, namespace=input.namespace, subject=input.subject, role=input.role
        )

    async def keeping() -> bool:
        return True

    async def widened_by(org: str, namespace: str, *_: Any) -> Any:
        return collection_wide_ack.Widening.inert(namespace)

    monkeypatch.setattr(grants, "create_grant", create_grant)
    monkeypatch.setattr(collection_wide_ack, "keeping", keeping)
    monkeypatch.setattr(collection_wide_ack, "widened_by", widened_by)
    out = await grants.handle_grants_create(_ask("group:eng", dry_run=True))
    assert (out.granted, out.preview) == (False, None)
    assert out.renewal is not None and out.renewal.renewals == []
    assert (written, world.audit, world.stored) == ([], [], [])
    out = await grants.handle_grants_create(_ask("group:eng", preview_sha256="a" * 64))
    assert out.granted and out.renewal is None
    assert [w.subject for w in written] == ["group:eng"]


async def test_a_confirm_stores_the_public_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the confirm's write, through the grant store, holds anything but one
    active row of `public` as viewer, with the expiry and reason it was sent."""
    rows: list[dict[str, Any]] = []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def canonical(org: str, subject: str) -> str:
        return subject

    @asynccontextmanager
    async def claim(*_: Any) -> AsyncIterator[None]:
        yield

    async def insert_row(row: dict[str, Any], **_: Any) -> None:
        rows.append(row)

    from server.auth import aliases

    monkeypatch.setattr(public_grant, "store_grant", grants.store_grant)
    monkeypatch.setattr(grants, "_enforce_code_ceiling", nothing)
    monkeypatch.setattr(grants, "refuse_new_name", nothing)
    monkeypatch.setattr(grants, "_refuse_accidental_downgrade", nothing)
    monkeypatch.setattr(grants, "grant_change", claim)
    monkeypatch.setattr(grants, "current_auth", lambda: None)
    monkeypatch.setattr(aliases, "canonical_subject", canonical)
    monkeypatch.setattr(grants_repo, "insert_row", insert_row)
    ends = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)
    h = await _dry_run()
    out = await grants.handle_grants_create(
        _ask(preview_sha256=h, expires_at=ends, reason="launch notes")
    )
    (row,) = rows
    assert isinstance(row.pop("version"), int)
    assert row == {
        "org": ORG,
        "namespace": COL,
        "subject": "public",
        "role": "viewer",
        "status": "active",
        "pending_role": None,
        "pending_since": None,
        "granted_at": out.granted_at,
        "granted_by": "admin",  # no caller: auth is off
        "revoked_at": None,
        "field_classes": [],
        "expires_at": ends.replace(tzinfo=None),
        "reason": "launch notes",
    }
    assert out.expires_at == row["expires_at"]


async def test_the_op_audit_row_holds_both_counts(world: World) -> None:
    h = await _dry_run()
    world.items, world.bare = 1003, 1002
    ends = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)
    asked = _ask(preview_sha256=h, expires_at=ends, reason="launch notes")
    out = await grants.handle_grants_create(asked)
    subject = grants.grants_create_audit_subject(asked, out.model_dump(mode="json"))
    assert (subject["dry_run"], subject["preview_hmac"]) == (False, public_previews.keyed(h))
    opened = "items_without_removals"
    assert (subject["previewed"][opened], subject["applied"][opened]) == (2, 1002)
    # The rest of the input as any grant's row keeps it: the plain hash by its length alone.
    added = {"dry_run", "preview_hmac", "previewed", "applied"}
    kept = {k: v for k, v in audit.input_subject(asked).items() if k not in added}
    assert {k: v for k, v in subject.items() if k not in added} == kept
    assert (subject["expires_at"], subject["reason"]) == (
        asked.model_dump(mode="json")["expires_at"],
        {"chars": len("launch notes")},
    )
    assert subject["preview_sha256"] == {"chars": 64}
    dry = _ask(dry_run=True)
    out = await grants.handle_grants_create(dry)
    subject = grants.grants_create_audit_subject(dry, out.model_dump(mode="json"))
    assert (subject["dry_run"], subject["preview_hmac"], subject["applied"]) == (
        True,
        public_previews.keyed(h),
        None,
    )
    # A dry run sent with an older hash records the hash it answered.
    world.grants.append({"subject": "everyone", "role": "viewer"})
    stale = _ask(dry_run=True, preview_sha256=h)
    out = await grants.handle_grants_create(stale)
    assert out.preview is not None and out.preview.preview_sha256 != h
    subject = grants.grants_create_audit_subject(stale, out.model_dump(mode="json"))
    answered = public_previews.keyed(out.preview.preview_sha256)
    assert (subject["dry_run"], subject["preview_hmac"]) == (True, answered)
    other = _ask("group:eng")
    assert grants.grants_create_audit_subject(other, {})["subject"] == "group:eng"


async def test_the_audit_rows_hold_nothing_the_caller_s_reach_decides(world: World) -> None:
    """Fails when the dry run's record or the confirm's op row names a place, holds a count
    taken over the caller's whole reach, under its removal entries or inside its read
    scope, or holds the hash it answered unkeyed, which a reader could test a guessed
    place's removal entry against: every build answers both as stored to every reader of
    the collection, one that holds fewer removal entries or whose token reads one end
    user's rows too. The confirm's caller is still answered them."""
    from server.erasure.domain.failure_reason import caller_audit_subject

    world.lapsing = [("col-w:col-launch#0", "everyone")]
    world.shadow = 7
    h = await _dry_run()
    asked = _ask(preview_sha256=h)
    out = await grants.handle_grants_create(asked)
    assert out.previewed is not None and out.applied is not None
    assert (out.applied.shadow_rows_withheld, out.applied.rows_readable) == (7, 3)
    assert out.applied.items_readable == 3
    assert [t.namespace for t in out.applied.lapsed_withheld] == ["col-w"]
    op_row = grants.grants_create_audit_subject(asked, out.model_dump(mode="json"))
    assert op_row["previewed"] == op_row["applied"] == out.previewed.model_dump(mode="json")
    for event, subject in ((PREVIEW_EVENT, world.audit[0]["subject"]), ("grants.create", op_row)):
        stored = subject if isinstance(subject, str) else json.dumps(subject)
        assert caller_audit_subject(event, stored, org=ORG) == stored
        for told in (
            "col-w",
            "lapsed_withheld",
            "shadow_rows_withheld",
            "rows_readable",
            "items_readable",
            h,
        ):
            assert told not in stored, (event, told)


@pytest.mark.parametrize("subject", ["public", "PUBLIC"])
def test_public_is_a_field_only_a_person_gives(subject: str) -> None:
    assert _public_person_fields(_ask(subject)) == ("subject",)
    for other in ("group:eng", "everyone", "user:public@example.com"):
        assert _public_person_fields(_ask(other)) == ()


async def test_a_grant_to_public_over_mcp_names_the_cli_pair() -> None:
    """Fails when an agent's grant to public reaches the handler over MCP, or its refusal
    does not name the dashboard's control, the dry run and its confirm, or names a platform
    admin among those who grant it (`public_grant` asks `authz.org_reach`); a grant to a
    group stays callable."""
    op = OPERATIONS_BY_NAME["grants.create"]
    refused = await mcp_call._person_field_refusal(1, op, _ask(), {}, "req-1")
    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["subject"])
    assert "Share → Grant readable outside the org…" in shown["instead"]
    assert "loom call grants.create" in shown["instead"]
    assert "dry_run" in shown["instead"] and "preview_sha256" in shown["instead"]
    assert "also an org admin, signed in on their own token" in shown["instead"]
    assert "platform admin" not in shown["instead"]
    assert shown["instead"] == mcp_op.person_field_refusal(op.name, ("subject",))["instead"]
    assert await mcp_call._person_field_refusal(1, op, _ask("group:eng"), {}, "req-1") is None


async def test_feeding_sources_are_cut_at_their_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    syncs = [
        (f"s{i:03}", "web", KnowledgeSourceSync(status="ok", last_synced_at=""))
        for i in range(FEEDING_SOURCES_MAX + 1)
    ]
    synced = KnowledgeSourceSync(status="ok", last_synced_at=GRANTED_AT.isoformat())
    syncs[0] = ("s000", "web", synced)

    async def source_syncs(org: str, namespace: str) -> list[Any]:
        return syncs

    monkeypatch.setattr(public_grant, "source_syncs", source_syncs)
    listed, cut = await public_grant.feeding_sources(ORG, COL)
    assert (len(listed), cut) == (FEEDING_SOURCES_MAX, True)
    assert (listed[0].last_synced_at, listed[1].last_synced_at) == (GRANTED_AT, None)
    del syncs[-1]
    assert (await public_grant.feeding_sources(ORG, COL))[1] is False


async def test_the_record_read_is_the_caller_s_own_within_a_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the confirm's read of a dry run's record finds one of another caller,
    collection or hash, one older than a day, or reads short of an acknowledged write."""
    sequential: list[bool] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        sequential.append(sequential_reads_active())
        return [{"subject": json.dumps({"preview_hmac": "b" * 64, "counts": {}})}]

    ch = RecordingCH().on("loom.audit_log", answer)
    found = await public_previews.recorded(ORG, COL, "a" * 64, ANA, ch=ch)  # type: ignore[arg-type]
    assert found == {"preview_hmac": "b" * 64, "counts": {}}
    (read,) = ch.calls
    sql = " ".join(read.sql.split())
    for term in (
        "org = {org:String}",
        "namespace = {ns:String}",
        "event_type = {event:String}",
        "actor = {actor:String}",
        "ts >= now64(3) - INTERVAL 1 DAY",
        "JSONExtractString(subject, 'preview_hmac') = {h:String}",
    ):
        assert term in sql, term
    assert read.params == {
        "org": ORG,
        "ns": COL,
        "event": "grants.public_preview",
        "actor": ANA,
        "h": public_previews.keyed("a" * 64),
    }
    assert sequential == [True]


async def test_the_document_counts_tell_every_reader_alike_what_no_removal_narrows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the collection's documents the caller reads leave out one an end user
    wrote (a document's end user records who wrote it and narrows no read) or count a
    document of its shadow, or when the count the audit rows keep differs between a
    reader that holds a removal entry and one that does not: it counts only the documents
    that carry none, which every reader of the collection reads."""
    from server.core import label_scope, naming
    from server.knowledge.store import documents

    shadow = naming.shadow_of(COL)
    entry = "col-n#0:everyone"
    # The current documents as stored: (namespace, the end user who wrote it, the removal
    # entries it carries).
    stored = [(COL, "-", ()), (COL, "ana", ()), (COL, "-", (entry,)), (shadow, "-", ())]
    unheld: dict[str, tuple[str, ...]] = {}

    async def scope(org: str, names: Sequence[str]) -> Any:
        return label_scope.LabelScope(targets=(COL,), unheld=unheld, shadows={shadow: (1,)})

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # As ClickHouse applies the condition: the names bound, less the rows carrying an
        # entry the request does not hold.
        assert "user_id" not in sql and "countIf(empty(reach_removed))" in sql
        names = {v for v in params.values() if isinstance(v, str)}
        hidden = {e for v in params.values() if isinstance(v, list) for e in v}
        kept = [held for ns, _, held in stored if ns in names and not hidden.intersection(held)]
        return [{"n": len(kept), "bare": sum(not held for held in kept)}]

    monkeypatch.setattr(label_scope, "scope", scope)
    ch = RecordingCH().on("loom.documents", answer)
    assert await documents.own_document_counts(ORG, COL, ch=ch) == (3, 2)  # type: ignore[arg-type]
    unheld[COL] = (entry,)
    assert await documents.own_document_counts(ORG, COL, ch=ch) == (2, 2)  # type: ignore[arg-type]


async def test_shadow_rows_withheld_counts_the_sets_the_public_does_not_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shadow row is counted as withheld though every namespace of its label
    set is public once the grant lands, when one naming a person or a namespace the public
    does not reach is not, when one whose set carries items, which a read for an audience
    never admits, is not, or when a label set the caller's scope does not admit is."""
    from server.core import label_scope, naming

    shadow = naming.shadow_of(COL)

    read = label_scope.LabelScope(targets=(COL,), shadows={shadow: (1, 2, 3, 5, 6, 7)})
    looked_up: list[set[str]] = []

    async def scope(org: str, names: Sequence[str]) -> Any:
        return read

    async def shadow_sets(org: str, shadows: Sequence[str]) -> dict[str, ShadowSets]:
        return {
            shadow: ShadowSets(
                (
                    ShadowSet(1, (f"{COL}#0", "wiki#0")),
                    ShadowSet(2, (f"{COL}#0",)),
                    ShadowSet(3, (f"{COL}#0", "user:ana@example.com")),
                    ShadowSet(4, ("team#0",)),
                    ShadowSet(5, (f"{COL}#0", "team#0")),
                    # A set that carries items stays withheld, though the public reaches
                    # every namespace it names.
                    ShadowSet(6, (f"{COL}#0", "docs#0"), item_set_id=9, item_count=1),
                    ShadowSet(7, (), item_set_id=9, item_count=1),
                )
            )
        }

    async def primitives(org: str, names: Any) -> label_scope.Primitives:
        looked_up.append(set(names))
        return label_scope.Primitives(public_direct=frozenset({"wiki", "docs"}))

    async def shadow_set_rows(
        org: str, at: str, *, scope: ReadFilters, label: Any, limit: int
    ) -> dict[int, int]:
        # Read under the request's label scope, whose removal entries it applies.
        assert (at, scope, label, limit) == (shadow, OWN_USER, read, namespace_labels.SETS_READ_MAX)
        return {1: 2, 2: 3, 3: 5, 4: 7, 5: 11, 6: 13, 7: 17}

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(labels, "shadow_set_rows", shadow_set_rows)
    # The memory rows are read inside the request's read scope.
    monkeypatch.setattr(labels, "request_scope", lambda: OWN_USER)
    assert await labels.shadow_rows_withheld(ORG, COL) == 5 + 11 + 13 + 17
    # The grants of a namespace only a set that carries items names are not read.
    assert len(looked_up) == 1 and "docs" not in looked_up[0]


async def test_shadow_rows_withheld_refuses_a_shadow_the_scope_did_not_read_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a label scope that could not read the shadow's sets answers a count, 0
    or one short of the sets it lost, rather than a retryable 503."""
    from server.core import label_scope, naming

    async def scope(org: str, names: Sequence[str]) -> Any:
        return label_scope.LabelScope(
            targets=(COL,), shadows={naming.shadow_of(COL): (1,)}, shadows_unread=True
        )

    async def unread(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("nothing is read past the scope")

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(namespace_labels, "shadow_sets", unread)
    monkeypatch.setattr(labels, "shadow_set_rows", unread)
    with pytest.raises(namespace_labels.LabelStateUnavailable) as e:
        await labels.shadow_rows_withheld(ORG, COL)
    assert (e.value.status_code, e.value.extra["reason"]) == (503, "label_state_unavailable")
    assert e.value.extra["retry_after_s"] > 0


async def test_shadow_rows_withheld_reads_the_shadow_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the count reads the shadow more than once however many label sets are
    withheld, or reads it when none is."""
    from server.core import label_scope, naming

    shadow = naming.shadow_of(COL)
    ids = range(1, 2 * label_scope.SHADOW_IDS_BOUND_MAX + 2)
    named = {"team#0"}
    reads: list[str] = []

    async def scope(org: str, names: Sequence[str]) -> Any:
        return label_scope.LabelScope(targets=(COL,), shadows={shadow: tuple(ids)})

    async def shadow_sets(org: str, shadows: Sequence[str]) -> dict[str, ShadowSets]:
        return {shadow: ShadowSets(tuple(ShadowSet(i, tuple(named)) for i in ids))}

    async def primitives(org: str, names: Any) -> label_scope.Primitives:
        return label_scope.Primitives(public_direct=frozenset({"wiki"}))

    async def shadow_set_rows(
        org: str, at: str, *, scope: ReadFilters, label: Any, limit: int
    ) -> dict[int, int]:
        reads.append(at)
        # A set the scope does not admit counts nothing.
        return {0: 9, **dict.fromkeys(ids, 2)}

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(labels, "shadow_set_rows", shadow_set_rows)
    assert await labels.shadow_rows_withheld(ORG, COL) == 2 * len(ids)
    assert reads == [shadow]
    named = {"wiki#0"}
    assert await labels.shadow_rows_withheld(ORG, COL) == 0
    assert reads == [shadow]


async def test_the_shadow_is_counted_by_label_set_in_one_statement() -> None:
    """Fails when the shadow's rows are read with a bound id list, or without the served
    memory rows and current documents of the shadow, by label set, in id order; when its
    memory rows are read past the request's read scope; or when a row the request's
    removal entries leave out, a lapsed one it does not hold or, while the removals are
    unread, one carrying an entry it does not hold, is counted."""
    from server.core import label_scope
    from server.memory.store import reads

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"label_set_id": 7, "n": 3}, {"label_set_id": 2**63 + 1, "n": 1}]

    ch = RecordingCH().on("loom.memory", answer)
    shadow = "col-launch~derived"
    label = label_scope.LabelScope(targets=(COL,))
    found = await reads.shadow_set_rows(
        ORG,
        shadow,
        scope=OWN_USER,
        label=label,
        limit=50_000,
        ch=ch,  # type: ignore[arg-type]
    )
    assert found == {7: 3, 2**63 + 1: 1}
    (read,) = ch.calls
    sql = " ".join(read.sql.split())
    assert read.params == {"org": ORG, "shadow": shadow, "cap": 50_000, "scope_uid": "ana"}
    assert "reach_removed" not in sql  # no entry to leave out
    memory, documents = sql.split("UNION ALL")
    assert "user_id = {scope_uid:String}" in memory
    assert "user_id" not in documents  # a document carries no read scope
    for term in (
        "FROM loom.memory FINAL",
        "FROM loom.documents FINAL",
        "superseded_at IS NULL",
        "tombstoned_at IS NULL",
        "UNION ALL",
        "GROUP BY label_set_id ORDER BY label_set_id LIMIT {cap:UInt64}",
    ):
        assert term in sql, term
    assert "Array(" not in sql
    # The removal entries the request leaves out apply to both halves, as for its target.
    unheld = label_scope.LabelScope(
        targets=(COL,), unheld={COL: ("team#0",)}, summary_unread=True, allowed=frozenset({"x"})
    )
    await reads.shadow_set_rows(ORG, shadow, scope=OWN_USER, label=unheld, limit=9, ch=ch)  # type: ignore[arg-type]
    read = ch.calls[-1]
    assert (read.params["lr_u"], read.params["lr_a"]) == (["team#0"], ["x"])
    for half in " ".join(read.sql.split()).split("UNION ALL"):
        assert "NOT hasAny(reach_removed, {lr_u:Array(String)})" in half
        assert "(empty(reach_removed) OR arrayAll(e -> has({lr_a:Array(String)}" in half
