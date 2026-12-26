# ruff: noqa: F811 — the `store` and `ch` fixtures are imported and named in signatures
"""A mapped live source over the in-memory store: an add that the deployment cannot serve
is refused before anything is read or stored, a passing add stores the source worker's
options and no credential, a spec sending a POST needs the admin's attestation, the
approval's golden check runs each operation through the source worker, a person's with
the approving admin's own account, and a re-add that moves the source to another worker
or profile waits for that check again."""

from __future__ import annotations

import contextlib
import copy
import json
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pydantic
import pytest

from server.auth import aliases, authz, context
from server.auth.jwt import AuthInfo
from server.core import pg
from server.core.errors import LoomServerError, ValidationError
from server.knowledge.app import mcp_worker_pg_directory
from server.knowledge.app.mcp_worker_authority import CurrentConnection
from server.knowledge.app.mcp_worker_read import LiveOpScope, WorkerLiveOpReply, WorkerReadRefused
from server.knowledge.domain.mcp_worker_source import ReaderConnection
from server.live.api.models_sources import (
    LiveSourceAddInput,
    LiveSourceApproveInput,
    LiveSourceListInput,
    LiveSourceSetSpecInput,
)
from server.live.app import egress_hosts, engines
from server.live.app import sources as handlers
from server.live.app.engines import mapped as engine
from server.live.domain import checks
from server.live.domain.mapped import MAX_LIVE_OPS
from server.live.domain.model import SourceRow
from server.operations.base import Role
from server.settings import settings
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse
from tests.unit.test_live_spec_ops import SpecCH, ch  # noqa: F401 — fixture reuse

ROOT = Path(__file__).resolve().parents[2]
OP: dict[str, Any] = json.loads(
    (ROOT / "source_worker/tests/fixtures/live_op_digest.json").read_text()
)["op"]
WORKER = UUID("5b0c7f3e-2d1a-4c8e-9f60-0a1b2c3d4e5f")
OTHER_WORKER = UUID("0f1e2d3c-4b5a-4968-8776-655443322110")
PROFILE = "a" * 64
OTHER_PROFILE = "c" * 64
ACCOUNT_PROFILE = "b" * 64
CONNECTION = UUID("7d9e8f10-1111-4222-8333-944455566677")
# The search operation a person reads with their own account, whose rows are search hits;
# it sends a POST.
SEARCH: dict[str, Any] = {
    "name": "find_issues",
    "description": "Issues whose text matches the words.",
    "kind": "search",
    "credential_mode": "connected",
    "call": {"method": "POST", "path": ["v1", "issues", "search"]},
    "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string", "maxLength": 200}},
        "required": ["query"],
    },
    "golden": {"query": "login"},
    "columns": [
        {"name": "id", "path": "$.key"},
        {"name": "title", "path": "$.summary"},
        {"name": "url", "path": "$.link"},
    ],
    "item": {"id": "id", "title": "title", "url": "url"},
}


def _columns(op: dict[str, Any]) -> list[dict[str, str]]:
    return [{"name": c["name"], "type": c.get("type", "string")} for c in op["columns"]]


@dataclass
class FakeWorker:
    """The source worker's routes: which workers are configured, which profiles approved,
    and each golden call it was sent."""

    workers: set[UUID] = field(default_factory=lambda: {WORKER})
    live_profiles: set[str] = field(default_factory=lambda: {PROFILE})
    account_profiles: set[str] = field(default_factory=lambda: {ACCOUNT_PROFILE})
    calls: list[LiveOpScope] = field(default_factory=list)
    # The reply to each operation by name; a declared-columns `ok` otherwise.
    replies: dict[str, WorkerLiveOpReply | WorkerReadRefused] = field(default_factory=dict)
    routes_read: int = 0

    def get(self, worker_id: UUID) -> FakeWorker | None:
        self.routes_read += 1
        return self if worker_id in self.workers else None

    def live_ops_permits(self, worker_id: UUID, org: str, digest: str) -> bool:
        return digest in self.live_profiles

    def permits(self, worker_id: UUID, org: str, digest: str, mode: str, *, team: bool) -> bool:
        return mode == "live" and digest in self.account_profiles

    async def live_op(
        self, scope: LiveOpScope, params: dict[str, Any], *, require_current: Any
    ) -> WorkerLiveOpReply:
        self.calls.append(scope)
        reply = self.replies.get(scope.op)
        if isinstance(reply, WorkerReadRefused):
            raise reply
        if reply is not None:
            return reply
        op = next(o for o in (OP, SEARCH) if o["name"] == scope.op)
        return WorkerLiveOpReply(status="ok", request_id=uuid4(), columns=_columns(op))


@pytest.fixture
def worker(store: Store, monkeypatch: pytest.MonkeyPatch) -> FakeWorker:
    fake = FakeWorker()
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    # The worker runtime starts only under the Postgres authority.
    monkeypatch.setattr(engine, "_routes", lambda: fake if pg.enabled() else None)
    return fake


@pytest.fixture
def accounts(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Each person's active account on the account profile: its connection generation."""
    held: dict[str, int] = {}

    async def active_account(
        org: str, ns: str, owner: str, worker_id: UUID, digest: str | None
    ) -> CurrentConnection | None:
        if owner not in held or digest is None:
            return None
        return CurrentConnection(
            ReaderConnection(owner, worker_id, CONNECTION, held[owner], digest), True
        )

    async def canonical_subject(org: str, subject: str) -> str:
        return subject.lower()

    monkeypatch.setattr(mcp_worker_pg_directory, "active_account", active_account)
    monkeypatch.setattr(aliases, "canonical_subject", canonical_subject)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    return held


def _add(**fields: Any) -> LiveSourceAddInput:
    return LiveSourceAddInput(
        **{
            "org": "acme",
            "namespace": "team",
            "name": "status",
            "engine": "mapped",
            "worker_id": str(WORKER),
            "profile_digest": PROFILE,
        }
        | fields
    )


async def _refusal(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        await call
    return e.value


@contextlib.contextmanager
def _as(subject: str, *, service: bool = False, creator: str = "") -> Iterator[None]:
    """A call in `subject`'s own sign-in session; a bot's own token when `service`, and a
    personal token `creator` minted, which reads as them, when `creator` is set."""
    auth = AuthInfo(
        subject=subject,
        org="acme",
        namespaces=("team",),
        roles=(Role.ADMIN,),
        is_service_account=service,
        # A person's own session; a bot's token has none.
        session_id="" if service else "s-1",
        issued_at=int(time.time()),
        creator=creator,
        reads_as_creator=bool(creator),
        parents=("t-1",) if creator else (),
    )
    token = context.current_auth_var.set(auth)
    try:
        yield
    finally:
        context.current_auth_var.reset(token)


# ---- the add


async def test_without_postgres_the_add_is_refused_before_anything(
    store: Store, worker: FakeWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    e = await _refusal(handlers.handle_add(_add()))
    assert isinstance(e, ValidationError) and e.status_code == 422
    assert e.message == engine.MAPPED_NEEDS_POSTGRES
    assert e.extra["reason"] == "engine_unavailable"
    assert worker.routes_read == 0 and store.rows == []


async def test_a_worker_no_route_reaches_is_refused(store: Store, worker: FakeWorker) -> None:
    e = await _refusal(handlers.handle_add(_add(worker_id=str(OTHER_WORKER))))
    assert (e.message, e.extra["reason"]) == (engine.NO_WORKER, "engine_unavailable")
    assert store.rows == []


async def test_an_engine_this_build_lacks_is_refused(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(engines.ENGINES, "mapped")
    e = await _refusal(handlers.handle_add(_add()))
    assert e.extra["reason"] == "engine_unavailable" and store.rows == []


async def test_each_engine_refuses_the_others_fields(store: Store, worker: FakeWorker) -> None:
    e = await _refusal(
        handlers.handle_add(
            LiveSourceAddInput(
                org="acme",
                namespace="team",
                name="events",
                host="db.example.com",
                login="reader",
                objects=["db.events"],
                credential="s3cret",
                worker_id=str(WORKER),
            )
        )
    )
    assert e.message == "`worker_id` is not an option of a clickhouse source"
    for extra in ({"credential": "s3cret"}, {"host": "api.example.com"}, {"login": "reader"}):
        e = await _refusal(handlers.handle_add(_add(**extra)))
        assert e.message == f"`{next(iter(extra))}` is not an option of a mapped source"
    e = await _refusal(handlers.handle_add(_add(profile_digest=None)))
    assert e.message == "`profile_digest` is required for a mapped source"
    assert store.rows == []


def test_the_options_have_a_shape() -> None:
    with pytest.raises(pydantic.ValidationError):
        _add(profile_digest="ABC")
    with pytest.raises(pydantic.ValidationError):
        _add(worker_id="not-a-uuid")
    with pytest.raises(pydantic.ValidationError):
        _add(placement_values=[""])


async def test_a_passing_add_stores_the_options_and_no_credential(
    store: Store, worker: FakeWorker
) -> None:
    out = await handlers.handle_add(_add(placement_values=["team-a"]))
    [row] = store.rows
    assert row["engine"] == "mapped" and row["credential_enc"] == ""
    assert (row["host"], row["login"], row["objects"]) == ("", "", [])
    assert json.loads(row["engine_json"]) == {
        "worker_id": str(WORKER),
        "profile_digest": PROFILE,
        "account_profile_digest": None,
        "placement_values": ["team-a"],
    }
    assert [(i["item"], i["code"], i["ok"]) for i in json.loads(row["check_items"])] == [
        (1, "worker_configured", True),
        (2, "profile_approved", True),
    ]
    assert row["check_state"] == "pending"
    assert egress_hosts.registration_hosts(SourceRow.of(row)) == []
    # The admin's row names the options.
    assert (out.worker_id, out.profile_digest, out.placement_values) == (
        str(WORKER),
        PROFILE,
        ["team-a"],
    )
    # A re-add that leaves the options out keeps them.
    await handlers.handle_add(
        LiveSourceAddInput(org="acme", namespace="team", name="status", limits={"max_in_flight": 2})
    )
    assert store.rows[-1]["engine_json"] == row["engine_json"]
    assert json.loads(store.rows[-1]["limits_json"])["max_in_flight"] == 2


async def test_an_unapproved_profile_refuses_the_add(store: Store, worker: FakeWorker) -> None:
    worker.live_profiles.clear()
    e = await _refusal(handlers.handle_add(_add()))
    assert f"Live profile {PROFILE[:12]} is not approved" in e.message
    assert store.rows == []


async def test_a_person_registration_needs_an_approved_account_profile(
    store: Store, worker: FakeWorker
) -> None:
    e = await _refusal(handlers.handle_add(_add(credential_mode="connected")))
    assert "need an approved account profile" in e.message and store.rows == []
    await handlers.handle_add(
        _add(credential_mode="connected", account_profile_digest=ACCOUNT_PROFILE)
    )
    items = json.loads(store.rows[-1]["check_items"])
    assert [(i["item"], i["code"], i["ok"]) for i in items][-1] == (
        3,
        "account_profile_approved",
        True,
    )


async def test_a_viewer_is_not_shown_the_options(
    store: Store, worker: FakeWorker, ch: SpecCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    await handlers.handle_add(_add(account_profile_digest=ACCOUNT_PROFILE))
    [admin] = (
        await handlers.handle_list(LiveSourceListInput(org="acme", namespace="team"))
    ).sources
    assert admin.account_profile_digest == ACCOUNT_PROFILE

    async def viewer(org: str, ns: str, role: Any = None) -> bool | None:
        return False

    monkeypatch.setattr(authz, "row_reach", viewer)
    [row] = (await handlers.handle_list(LiveSourceListInput(org="acme", namespace="team"))).sources
    assert row.worker_id is row.profile_digest is row.account_profile_digest is None
    assert row.placement_values is None


# ---- the spec and its approval


def _set(live_ops: list[dict[str, Any]], **fields: Any) -> LiveSourceSetSpecInput:
    return LiveSourceSetSpecInput(
        org="acme", namespace="team", name="status", spec={"live_ops": live_ops}, **fields
    )


def _approve(digest: str) -> LiveSourceApproveInput:
    return LiveSourceApproveInput(org="acme", namespace="team", name="status", digest=digest)


async def _registered(store: Store, **fields: Any) -> None:
    await handlers.handle_add(_add(account_profile_digest=ACCOUNT_PROFILE, **fields))


def test_attestations_name_at_most_a_specs_operations() -> None:
    names = [f"op_{i}" for i in range(MAX_LIVE_OPS)]
    assert _set([OP], attest_read_posts=names).attest_read_posts == names
    with pytest.raises(pydantic.ValidationError):
        _set([OP], attest_read_posts=[*names, "one_more"])


async def test_a_post_without_attestation_stores_nothing(
    store: Store, worker: FakeWorker, ch: SpecCH
) -> None:
    await _registered(store)
    written = len(store.rows)
    e = await _refusal(handlers.handle_set_spec(_set([OP, SEARCH])))
    assert e.extra["reason"] == "attestation_missing"
    assert e.extra["operation"] == "find_issues"
    assert len(store.rows) == written and store.specs == []


async def test_approval_runs_each_operation_through_the_worker(
    store: Store, worker: FakeWorker, ch: SpecCH, accounts: dict[str, int]
) -> None:
    await _registered(store)
    out = await handlers.handle_set_spec(_set([OP, SEARCH], attest_read_posts=["find_issues"]))
    assert out.state == "pending" and out.added == ["find_issues", "service_status"]
    # The attestation is the request's: the stored spec holds the operations alone.
    header = json.loads(next(r for r in store.specs if r["operation"] == "")["definition"])
    assert "attested" not in header
    accounts["admin@example.com"] = 3
    with _as("Admin@example.com"):
        approved = await handlers.handle_approve(_approve(out.digest))
    by_op = {s.op: s for s in worker.calls}
    assert sorted(by_op) == ["find_issues", "service_status"]
    # A person's operation reads the approving admin's own account; a service one names
    # the caller's principal set.
    person = by_op["find_issues"]
    assert person.credential_mode == "connected" and person.requester == "admin@example.com"
    assert person.account is not None and person.account.connection_generation == 3
    assert by_op["service_status"].account is None
    assert by_op["service_status"].credential_mode == "service"
    assert approved.active_spec == out.digest and approved.check_state == "ready"
    golden = json.loads(store.rows[-1]["check_items"])[-1]
    assert (golden["item"], golden["code"], golden["ok"]) == (4, "golden", True)
    cards = {c.id: c for c in approved.operations}
    assert (cards["find_issues"].credential_mode, cards["find_issues"].attested) == (
        "connected",
        True,
    )
    assert (cards["service_status"].credential_mode, cards["service_status"].attested) == (
        "service",
        False,
    )


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (
            WorkerLiveOpReply.model_validate(
                {
                    "status": "refused",
                    "reason": "mapping_changed",
                    "request_id": "00000000-0000-4000-8000-000000000000",
                },
                strict=False,
            ),
            "mapping_changed",
        ),
        (WorkerReadRefused("denied"), "denied"),
        (
            WorkerLiveOpReply.model_validate(
                {
                    "status": "ok",
                    "request_id": "00000000-0000-4000-8000-000000000000",
                    "columns": [{"name": "state", "type": "string"}],
                },
                strict=False,
            ),
            "columns_missing",
        ),
        # The golden answer passed the operation's byte bound: no retry of it passes.
        (
            WorkerLiveOpReply.model_validate(
                {
                    "status": "cut_off",
                    "reason": "bytes",
                    "request_id": "00000000-0000-4000-8000-000000000000",
                },
                strict=False,
            ),
            "cut_off",
        ),
        # The worker's schema refuses the golden parameters: no retry of them passes.
        (
            WorkerLiveOpReply.model_validate(
                {
                    "status": "refused",
                    "reason": "param_invalid",
                    "parameter": "service",
                    "request_id": "00000000-0000-4000-8000-000000000000",
                },
                strict=False,
            ),
            "golden_params_invalid",
        ),
    ],
)
async def test_a_failed_golden_call_refuses_the_approval(
    store: Store,
    worker: FakeWorker,
    ch: SpecCH,
    reply: WorkerLiveOpReply | WorkerReadRefused,
    code: str,
) -> None:
    await _registered(store)
    out = await handlers.handle_set_spec(_set([OP]))
    worker.replies["service_status"] = reply
    written = len(store.rows)
    with _as("admin@example.com"):
        e = await _refusal(handlers.handle_approve(_approve(out.digest)))
    assert e.extra["reason"] == "check_failed"
    [item] = e.extra["checks"]
    assert (item["code"], item["operation"]) == ("golden", "service_status")
    assert e.message == f"Operation service_status failed its golden call ({code})."
    assert item["statement"] == checks.MAPPED_GOLDEN_FIXES[code]
    assert len(store.rows) == written


async def test_a_person_operation_needs_the_approvers_own_account(
    store: Store, worker: FakeWorker, ch: SpecCH, accounts: dict[str, int]
) -> None:
    await _registered(store)
    out = await handlers.handle_set_spec(_set([SEARCH], attest_read_posts=["find_issues"]))
    # A bot approving has no account of its own.
    accounts["ci-bot"] = 1
    with _as("ci-bot", service=True):
        e = await _refusal(handlers.handle_approve(_approve(out.digest)))
    assert "no_account" in e.message and worker.calls == []


async def test_a_token_the_admin_minted_approves_with_no_account(
    store: Store, worker: FakeWorker, ch: SpecCH, accounts: dict[str, int]
) -> None:
    await _registered(store)
    out = await handlers.handle_set_spec(_set([SEARCH], attest_read_posts=["find_issues"]))
    # The admin holds an account, but a token they minted, even one reading as them, is
    # not their own sign-in session: the golden call never drives their account.
    accounts["admin@example.com"] = 1
    with _as("agent-1", creator="admin@example.com"):
        e = await _refusal(handlers.handle_approve(_approve(out.digest)))
    assert "no_account" in e.message and worker.calls == []


async def test_with_no_account_not_even_a_service_operation_is_sent(
    store: Store, worker: FakeWorker, ch: SpecCH, accounts: dict[str, int]
) -> None:
    await _registered(store)
    out = await handlers.handle_set_spec(_set([OP, SEARCH], attest_read_posts=["find_issues"]))
    # The service operation's call could pass, but no approval can without the account.
    with _as("admin@example.com"):
        e = await _refusal(handlers.handle_approve(_approve(out.digest)))
    [item] = e.extra["checks"]
    assert (item["code"], item["operation"]) == ("golden", "find_issues")
    assert e.message == "Operation find_issues failed its golden call (no_account)."
    assert worker.calls == []


async def test_a_spec_set_with_a_post_records_its_operations(store: Store) -> None:
    subject = handlers.set_spec_audit_subject(
        _set([OP, SEARCH], attest_read_posts=["find_issues"]),
        {"digest": "d" * 64, "state": "pending"},
    )
    assert subject["operations"] == 2


def test_attest_read_posts_names_operations() -> None:
    with pytest.raises(pydantic.ValidationError):
        _set([OP], attest_read_posts=["Not An Id"])
    assert _set([OP]).attest_read_posts == []


async def test_a_clickhouse_spec_refuses_an_attestation(
    store: Store, ch: SpecCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed()
    raw = json.loads((ROOT / "tests/fixtures/live/spec_events.json").read_text())
    e = await _refusal(
        handlers.handle_set_spec(
            LiveSourceSetSpecInput(
                org="acme",
                namespace="team",
                name="events",
                spec=copy.deepcopy(raw),
                attest_read_posts=["recent"],
            )
        )
    )
    assert e.extra["reason"] == "spec_invalid"
    assert e.message == "attest_read_posts: only a mapped source takes attest_read_posts."


async def test_a_recheck_runs_items_one_to_three_and_keeps_the_golden_item(
    store: Store, worker: FakeWorker, ch: SpecCH
) -> None:
    await _registered(store)
    out = await handlers.handle_set_spec(_set([OP]))
    with _as("admin@example.com"):
        await handlers.handle_approve(_approve(out.digest))
    sent = len(worker.calls)
    row = await handlers.recheck("acme", "team", "status", notify=False)
    assert row is not None and row["check_state"] == "ready"
    assert [(i["item"], i["code"]) for i in json.loads(row["check_items"])] == [
        (1, "worker_configured"),
        (2, "profile_approved"),
        (3, "account_profile_approved"),
        (4, "golden"),
    ]
    # Nothing is sent to the worker: the golden item stays as approval left it.
    assert len(worker.calls) == sent
    # The operator withdrew the live profile: the next run refuses the source.
    worker.live_profiles.clear()
    refused = await handlers.recheck("acme", "team", "status", notify=False)
    assert refused is not None and refused["check_state"] == "refused"


@pytest.mark.parametrize(
    "moved",
    [{"profile_digest": OTHER_PROFILE}, {"worker_id": str(OTHER_WORKER)}],
    ids=["profile", "worker"],
)
async def test_a_readd_to_another_profile_or_worker_waits_for_the_golden_check(
    store: Store, worker: FakeWorker, ch: SpecCH, moved: dict[str, Any]
) -> None:
    worker.workers.add(OTHER_WORKER)
    worker.live_profiles.add(OTHER_PROFILE)
    await _registered(store)
    out = await handlers.handle_set_spec(_set([OP]))
    with _as("admin@example.com"):
        await handlers.handle_approve(_approve(out.digest))
    # A re-add that changes only where rows are placed keeps the golden check.
    await handlers.handle_add(
        LiveSourceAddInput(org="acme", namespace="team", name="status", placement_values=["a"])
    )
    assert store.rows[-1]["check_state"] == "ready"
    await handlers.handle_add(
        LiveSourceAddInput(org="acme", namespace="team", name="status", **moved)
    )
    row = store.rows[-1]
    # The operations never ran there: the approved spec waits for approval again.
    assert (row["check_state"], row["active_spec"], row["pending_spec"]) == (
        "pending",
        out.digest,
        out.digest,
    )
    assert "golden" not in [i["code"] for i in json.loads(row["check_items"])]
