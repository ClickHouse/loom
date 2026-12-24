"""A grant of a collection to `public` (`public_grant`): refused unless the collection may
be opened and its caller may open it; a dry run that records what it counts and grants
nothing; and a confirm that grants only with the hash of its caller's own dry run, with
the dry run's counts and the counts taken again. Fake stores."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from server.auth import authz, machines, namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts, Withheld
from server.core.ch import sequential_reads_active
from server.core.errors import (
    AuthInsufficientError,
    LoomServerError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import GrantChange
from server.identity.api.models_grants import (
    GrantsCreateInput,
    PublicGrantCounts,
    WithheldTarget,
)
from server.identity.api.ops_grants import _public_person_fields
from server.identity.app import grants, namespace_classification, public_grant
from server.identity.domain.public_grant_audit import PREVIEW_EVENT as PREVIEW
from server.identity.domain.public_grant_audit import counted_places
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.identity.store import public_previews
from server.knowledge.api.models_sources import KnowledgeSourceSync
from server.memory.app import labels
from server.memory.app.search import pg_validation
from server.observability import audit
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_call, mcp_op
from tests.unit.ch_fake import RecordingCH

ORG, COL = "acme", "col-launch"
ANA, BO = "human:ana", "human:bo"
GRANTED_AT = datetime(2026, 3, 2, 9, 30)


class World:
    """The collection and its caller, as the fakes answer them, and what the calls did."""

    def __init__(self) -> None:
        self.actor = ANA
        self.org_admin = True
        self.restricted = False
        # The collection's classification as its directory row stores it.
        self.classification = "standard"
        self.fleet = True
        self.items, self.memories, self.records, self.shadow = 3, 2, 1, 0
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


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def is_restricted(org: str, namespace: str) -> bool:
        return w.restricted

    async def fleet_at(ch: Any, migration: int) -> bool:
        return w.fleet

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
        return list(w.lapsing)

    async def lapse_decision(
        org: str, change: GrantChange
    ) -> tuple[list[tuple[str, str]], tuple[list[Withheld], bool]]:
        return list(w.lapsing), lapsed(change)

    async def stored_settings(org: str, namespace: str) -> NamespaceLabelFacts:
        return NamespaceLabelFacts(default_label=w.default_label)

    async def active_on(org: str, namespace: str) -> list[dict[str, Any]]:
        return list(w.grants)

    async def source_syncs(org: str, namespace: str) -> list[Any]:
        return []

    @asynccontextmanager
    async def published_reads(org: str, names: Sequence[str], *_: Any) -> AsyncIterator[None]:
        yield

    async def memory_tally(org: str, namespace: str, *, stored_only: bool) -> tuple[int, None]:
        # The collection's own rows: its shadow's are counted apart.
        assert stored_only
        w.counted += 1
        return w.memories, None

    async def record_tally(org: str, namespace: str) -> tuple[int, None]:
        return w.records, None

    async def shared_document_count(org: str, namespace: str) -> int:
        return w.items

    async def shadow_rows_withheld(org: str, namespace: str) -> int:
        return w.shadow

    async def emit_strict(event_type: str, **row: Any) -> str:
        # Stored as the audit table holds it: the subject as JSON text.
        w.audit.append({"event_type": event_type, **row, "subject": json.dumps(row["subject"])})
        return "0" * 64

    async def recorded(
        org: str, namespace: str, preview_sha256: str, actor: str, *, ch: Any = None
    ) -> dict[str, Any] | None:
        # As `_RECORDED` filters: the caller's own record on the collection with the hash.
        for row in reversed(w.audit):
            subject = json.loads(row["subject"])
            key = (row["event_type"], row["org"], row["namespace"], row["actor"])
            if key == (public_previews.EVENT, org, namespace, actor) and (
                subject["preview_sha256"] == preview_sha256
            ):
                return subject
        return None

    async def store_grant(
        input: GrantsCreateInput, *_: Any, public_grant: bool = False, **__: Any
    ) -> tuple[datetime, str]:
        w.stored.append((input, public_grant))
        return GRANTED_AT, input.subject

    monkeypatch.setattr(namespace_classification, "is_restricted", is_restricted)
    monkeypatch.setattr(public_grant, "current_auth", lambda: object())
    monkeypatch.setattr(authz, "org_wide_admin", lambda auth, org: w.org_admin)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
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
    monkeypatch.setattr(public_grant, "shared_document_count", shared_document_count)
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
    with the counts it answers, under its caller; it holds no claim."""
    world.lapsing = [("t1:col-launch#0", "public")]
    out = await grants.handle_grants_create(_ask(" Public ", dry_run=True))
    assert (out.granted, out.granted_at, out.subject, out.role) == (False, None, "public", "viewer")
    assert out.preview is not None
    assert (out.preview.items_readable, out.preview.rows_readable) == (3, 3)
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
    assert subject["preview_sha256"] == out.preview.preview_sha256
    assert PublicGrantCounts.model_validate(subject["counts"]) == PublicGrantCounts(
        **out.preview.model_dump(exclude={"preview_sha256"})
    )


async def test_a_grant_without_its_hash_answers_a_dry_run(world: World) -> None:
    out = await grants.handle_grants_create(_ask())
    assert (out.granted, out.preview is not None, world.stored) == (False, True, [])
    assert len(world.audit) == 1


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
    reads the stored classification outside its collection's account claim."""
    h = await _dry_run()
    world.items = 1003
    out = await grants.handle_grants_create(_ask(preview_sha256=h))
    assert (out.granted, out.granted_at, out.preview) == (True, GRANTED_AT, None)
    assert out.previewed is not None and out.applied is not None
    assert (out.previewed.items_readable, out.applied.items_readable) == (3, 1003)
    ((stored, flag),) = world.stored
    assert (stored.subject, stored.role, flag) == ("public", "viewer", True)
    assert len(world.audit) == 1  # the confirm writes no record of its own
    assert (world.claims, world.classified) == ([(ORG, COL)], [(True, True)])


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
    h = await public_grant.decision_hash(ORG, COL)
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
    world.audit[0]["subject"] = json.dumps({"preview_sha256": h, "counts": {"items": "x"}})
    with pytest.raises(PreconditionFailedError) as e:
        await grants.handle_grants_create(_ask(preview_sha256=h))
    assert _reason(e) == "preview_required"


@pytest.mark.parametrize(
    ("change", "error", "status", "reason"),
    [
        ({"role": "writer"}, ValidationError, 422, "public_grant_role"),
        ({"restricted": True}, ValidationError, 422, "public_grant_restricted"),
        ({"org_admin": False}, AuthInsufficientError, 403, "public_grant_admin"),
        ({"fleet": False}, OverloadedError, 503, "rollout_incomplete"),
    ],
)
async def test_a_grant_the_caller_may_not_make_is_refused_before_its_dry_run(
    world: World, change: dict[str, Any], error: type[LoomServerError], status: int, reason: str
) -> None:
    """Fails when a grant to public of more than viewer, of a restricted collection, by an
    admin of the collection who is not an org admin, or while a live replica does not read
    public grants answers anything but its refusal, or records a dry run."""
    role = change.pop("role", "viewer")
    for name, value in change.items():
        setattr(world, name, value)
    asked = GrantsCreateInput(org=ORG, namespace=COL, subject="public", role=role, dry_run=True)
    with pytest.raises(error) as e:
        await grants.handle_grants_create(asked)
    assert (e.value.status_code, _reason(e)) == (status, reason)
    if reason == "rollout_incomplete":
        assert e.value.to_detail()["retry_after_s"] == 30
    assert (world.audit, world.stored) == ([], [])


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


@pytest.mark.parametrize("fields", [{"dry_run": True}, {"preview_sha256": "a" * 64}])
async def test_a_grant_to_another_subject_has_nothing_to_preview(
    world: World, monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any]
) -> None:
    """Fails when a grant to a subject other than public, sent with `dry_run` or
    `preview_sha256`, writes the grant instead of refusing the preview it has none of."""
    written: list[GrantsCreateInput] = []

    async def create_grant(input: GrantsCreateInput, *_: Any) -> None:
        written.append(input)

    monkeypatch.setattr(grants, "create_grant", create_grant)
    with pytest.raises(ValidationError) as e:
        await grants.handle_grants_create(_ask("group:eng", **fields))
    assert (e.value.status_code, _reason(e)) == (422, "nothing_to_preview")
    assert (written, world.audit, world.stored) == ([], [], [])
    await grants.handle_grants_create(_ask("group:eng"))
    assert [w.subject for w in written] == ["group:eng"]


async def test_a_confirm_stores_the_public_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the confirm's write, through the grant store, holds anything but one
    active row of `public` as viewer."""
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
    h = await _dry_run()
    out = await grants.handle_grants_create(_ask(preview_sha256=h))
    (row,) = rows
    assert (row["namespace"], row["subject"], row["role"], row["status"]) == (
        COL,
        "public",
        "viewer",
        "active",
    )
    assert row["revoked_at"] is None and out.granted_at == row["granted_at"]


async def test_the_op_audit_row_holds_both_counts(world: World) -> None:
    h = await _dry_run()
    world.items = 1003
    asked = _ask(preview_sha256=h)
    out = await grants.handle_grants_create(asked)
    subject = grants.grants_create_audit_subject(asked, out.model_dump(mode="json"))
    assert (subject["dry_run"], subject["preview_sha256"]) == (False, h)
    assert (subject["previewed"]["items_readable"], subject["applied"]["items_readable"]) == (
        3,
        1003,
    )
    dry = _ask(dry_run=True)
    out = await grants.handle_grants_create(dry)
    subject = grants.grants_create_audit_subject(dry, out.model_dump(mode="json"))
    assert (subject["dry_run"], subject["preview_sha256"], subject["applied"]) == (True, h, None)
    # A dry run sent with an older hash records the hash it answered.
    world.grants.append({"subject": "everyone", "role": "viewer"})
    stale = _ask(dry_run=True, preview_sha256=h)
    out = await grants.handle_grants_create(stale)
    assert out.preview is not None and out.preview.preview_sha256 != h
    subject = grants.grants_create_audit_subject(stale, out.model_dump(mode="json"))
    assert (subject["dry_run"], subject["preview_sha256"]) == (True, out.preview.preview_sha256)
    other = _ask("group:eng")
    assert grants.grants_create_audit_subject(other, {})["subject"] == "group:eng"


@pytest.mark.parametrize("subject", ["public", "PUBLIC"])
def test_public_is_a_field_only_a_person_gives(subject: str) -> None:
    assert _public_person_fields(_ask(subject)) == ("subject",)
    for other in ("group:eng", "everyone", "user:public@example.com"):
        assert _public_person_fields(_ask(other)) == ()


def test_a_grant_to_public_over_mcp_names_the_cli_pair() -> None:
    """Fails when an agent's grant to public reaches the handler over MCP, or its refusal
    does not name the dry run and its confirm; a grant to a group stays callable."""
    op = OPERATIONS_BY_NAME["grants.create"]
    refused = mcp_call._person_field_refusal(1, op, _ask(), {}, "req-1")
    assert refused is not None
    shown = refused["result"]["structuredContent"]
    assert (shown["code"], shown["fields"]) == ("OP_NOT_ON_MCP", ["subject"])
    assert "loom call grants.create" in shown["instead"]
    assert "dry_run" in shown["instead"] and "preview_sha256" in shown["instead"]
    assert shown["instead"] == mcp_op.person_field_refusal(op.name, ("subject",))["instead"]
    assert mcp_call._person_field_refusal(1, op, _ask("group:eng"), {}, "req-1") is None


async def test_feeding_sources_are_cut_at_their_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    syncs = [
        (f"s{i:03}", "web", KnowledgeSourceSync(status="ok", last_synced_at=""))
        for i in range(public_grant.FEEDING_SOURCES_MAX + 1)
    ]
    synced = KnowledgeSourceSync(status="ok", last_synced_at=GRANTED_AT.isoformat())
    syncs[0] = ("s000", "web", synced)

    async def source_syncs(org: str, namespace: str) -> list[Any]:
        return syncs

    monkeypatch.setattr(public_grant, "source_syncs", source_syncs)
    listed, cut = await public_grant.feeding_sources(ORG, COL)
    assert (len(listed), cut) == (public_grant.FEEDING_SOURCES_MAX, True)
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
        return [{"subject": json.dumps({"preview_sha256": "a" * 64, "counts": {}})}]

    ch = RecordingCH().on("loom.audit_log", answer)
    found = await public_previews.recorded(ORG, COL, "a" * 64, ANA, ch=ch)  # type: ignore[arg-type]
    assert found == {"preview_sha256": "a" * 64, "counts": {}}
    (read,) = ch.calls
    sql = " ".join(read.sql.split())
    for term in (
        "org = {org:String}",
        "namespace = {ns:String}",
        "event_type = {event:String}",
        "actor = {actor:String}",
        "ts >= now64(3) - INTERVAL 1 DAY",
        "JSONExtractString(subject, 'preview_sha256') = {h:String}",
    ):
        assert term in sql, term
    assert read.params == {
        "org": ORG,
        "ns": COL,
        "event": "grants.public_preview",
        "actor": ANA,
        "h": "a" * 64,
    }
    assert sequential == [True]


async def test_shadow_rows_withheld_counts_the_sets_the_public_does_not_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shadow row is counted as withheld though every namespace of its label
    set is public once the grant lands, when one naming a person or a namespace the public
    does not reach is not, or when a label set the caller's scope does not admit is."""
    from server.core import label_scope, naming

    shadow = naming.shadow_of(COL)

    async def scope(org: str, names: Sequence[str]) -> Any:
        return label_scope.LabelScope(targets=(COL,), shadows={shadow: (1, 2, 3, 5)})

    async def shadow_sets(org: str, shadows: Sequence[str]) -> dict[str, Any]:
        return {
            shadow: (
                (1, (f"{COL}#0", "wiki#0")),
                (2, (f"{COL}#0",)),
                (3, (f"{COL}#0", "user:ana@example.com")),
                (4, ("team#0",)),
                (5, (f"{COL}#0", "team#0")),
            )
        }

    async def primitives(org: str, names: Any) -> label_scope.Primitives:
        return label_scope.Primitives(public_direct=frozenset({"wiki"}))

    async def shadow_set_rows(org: str, at: str, *, limit: int) -> dict[int, int]:
        assert (at, limit) == (shadow, namespace_labels.SETS_READ_MAX)
        return {1: 2, 2: 3, 3: 5, 4: 7, 5: 11}

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "primitives", primitives)
    monkeypatch.setattr(labels, "shadow_set_rows", shadow_set_rows)
    assert await labels.shadow_rows_withheld(ORG, COL) == 5 + 11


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

    async def shadow_sets(org: str, shadows: Sequence[str]) -> dict[str, Any]:
        return {shadow: tuple((i, tuple(named)) for i in ids)}

    async def primitives(org: str, names: Any) -> label_scope.Primitives:
        return label_scope.Primitives(public_direct=frozenset({"wiki"}))

    async def shadow_set_rows(org: str, at: str, *, limit: int) -> dict[int, int]:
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
    memory rows and current documents of the shadow, by label set, in id order."""
    from server.memory.store import reads

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"label_set_id": 7, "n": 3}, {"label_set_id": 2**63 + 1, "n": 1}]

    ch = RecordingCH().on("loom.memory", answer)
    shadow = "col-launch~derived"
    found = await reads.shadow_set_rows(ORG, shadow, limit=50_000, ch=ch)  # type: ignore[arg-type]
    assert found == {7: 3, 2**63 + 1: 1}
    (read,) = ch.calls
    sql = " ".join(read.sql.split())
    assert read.params == {"org": ORG, "shadow": shadow, "cap": 50_000}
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


def _counts(*places: str, **fields: Any) -> dict[str, Any]:
    """Counts as a public grant's audit row stores them, with `places` lapsing."""
    lapsed = [WithheldTarget(namespace=p, rows=40, by_rule={"everyone": 40}) for p in places]
    counts = PublicGrantCounts(
        items_readable=3, rows_readable=4, lapsed_withheld=lapsed, shadow_rows_withheld=7
    )
    return {**counts.model_dump(mode="json"), **fields}


def _record(counts: dict[str, Any]) -> str:
    return json.dumps({"preview_sha256": "a" * 64, "counts": counts})


def test_an_audit_reader_is_told_only_the_places_it_reads() -> None:
    """Fails when a public grant's dry run record or its confirm's row, as `audit.list`,
    `erasure.export` and a snapshot return it, names a place its reader does not read, or
    tells the counts taken over the dry run caller's whole reach; or when its bytes differ
    with what such a place holds."""
    from server.erasure.domain.failure_reason import caller_audit_subject

    mine = frozenset({COL})
    record = _record(_counts("col-w", COL))
    alone = caller_audit_subject(PREVIEW, record, readable_places=mine)
    shown = json.loads(alone)["counts"]
    assert [p["namespace"] for p in shown["lapsed_withheld"]] == [COL]
    assert (shown["items_readable"], shown["rows_readable"], shown["caller_counts"]) == (
        3,
        4,
        "withheld",
    )
    assert "shadow_rows_withheld" not in shown and "lapsed_withheld_truncated" not in shown
    # Whether the place the reader cannot read is listed, and what the counts over the
    # caller's whole reach hold; a field no rule classes is dropped.
    for other in (_counts(COL), _counts(COL, shadow_rows_withheld=0), _counts(COL, foo=1)):
        assert caller_audit_subject(PREVIEW, _record(other), readable_places=mine) == alone
    both = caller_audit_subject(PREVIEW, record, readable_places=frozenset({COL, "col-w"}))
    assert [p["namespace"] for p in json.loads(both)["counts"]["lapsed_withheld"]] == [
        "col-w",
        COL,
    ]
    assert "col-w" not in caller_audit_subject(PREVIEW, record)
    confirm = json.dumps(
        {"subject": "public", "dry_run": False, "previewed": _counts("col-w"), "applied": None}
    )
    scoped = json.loads(caller_audit_subject("grants.create", confirm))
    assert scoped["previewed"]["lapsed_withheld"] == [] and scoped["applied"] is None
    for stored in (json.dumps({"subject": "group:eng", "role": "viewer"}), "not json"):
        assert caller_audit_subject("grants.create", stored) == stored


def test_a_cut_list_of_places_is_withheld_whole() -> None:
    """Fails when a list cut at its bound is shown in part: which places it holds follows
    the places of the caller's reach, read or not."""
    from server.erasure.domain.failure_reason import caller_audit_subject

    record = _record(_counts("col-w", COL, lapsed_withheld_truncated=True))
    assert counted_places(PREVIEW, record) == []
    shown = json.loads(
        caller_audit_subject(PREVIEW, record, readable_places=frozenset({COL, "col-w"}))
    )
    assert "lapsed_withheld" not in shown["counts"]


async def test_the_places_of_an_audit_page_are_checked_with_its_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the places a public grant's rows list are not checked against the
    caller's reach in the one check of the page's copy sources."""
    from server.memory.app import copy_rule_audit

    asked: list[list[str]] = []

    async def named_namespaces(org: str, names: Any, *, op: str, transport: str) -> frozenset[str]:
        asked.append(sorted(n for n in names if n))
        return frozenset({COL})

    monkeypatch.setattr(copy_rule_audit, "named_namespaces", named_namespaces)
    page = [
        (PREVIEW, _record(_counts("col-w", COL))),
        ("grants.create", json.dumps({"subject": "public", "applied": _counts(COL)})),
        ("memory.copy_to", json.dumps({"from_namespace": "team"})),
    ]
    readable = await copy_rule_audit.readable_sources(ORG, page, op="audit.list")
    assert readable == frozenset({COL})
    assert asked == [[COL, COL, "col-w", "team"]]
