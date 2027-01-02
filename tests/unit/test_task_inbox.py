"""Task inbox plane — the state machine over an in-memory
repository, the trust policy, the lease arbitration, and the sweeper.

Every `task.*` / `inbox.*` operation is named here (the registry-coverage
test asks for that): inbox.register, inbox.list, inbox.policy_set,
inbox.policy_list, inbox.principals, task.resume, task.create, task.accept, task.pull, task.claim,
task.heartbeat, task.progress, task.defer, task.block, task.unblock,
task.complete, task.fail, task.wont_do, task.cancel, task.reopen,
task.update, task.reassign, task.get, task.list, task.counts, task.history,
task.updates. Loom stores the trust mode the owner sets and never moves it.
"""

from __future__ import annotations

import asyncio
import functools
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pydantic
import pytest
from fastapi import HTTPException

from server.core import pg
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from server.tasks.api import models_task as wire
from server.tasks.api import ops_task
from server.tasks.app import common, inboxes, per_item, reads, sweep, transitions, trust
from server.tasks.store import repo as repo
from server.tasks.store import rows
from server.tasks.store.repo import ClaimResult, KeeperLeases, resolve_policy
from server.tasks.store.rows import EventPage
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH
from tests.unit.claims_fake import memory_claims

ORG = "acme"

# The modules the handlers live in. A name a test replaces is replaced in
# each module that binds it, so every caller sees the replacement.
HANDLER_MODULES = (common, trust, inboxes, transitions, reads, sweep, per_item)


def patch_handlers(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    bound = [m for m in HANDLER_MODULES if hasattr(m, name)]
    assert bound, name
    for m in bound:
        monkeypatch.setattr(m, name, value)


# ------------------------------------------------------------ fakes


class FakeLeases:
    """The arbitration contract: one winner per fence, fence-gated writes."""

    name = "fake"

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []

    async def ensure_row(
        self, task_id: str, org: str, inbox: str, fence: int, *, reset_idle: bool = False
    ) -> bool:
        if task_id not in self.rows:
            self.rows[task_id] = {"owner": "", "fence": fence, "lease_until": None}
            return True
        row = self.rows[task_id]
        if reset_idle and row["owner"] == "" and row["fence"] < fence:
            row["fence"] = fence
        return False

    async def try_claim(self, task_id, claimant, *, expected_fence, lease_until) -> ClaimResult:
        row = self.rows.get(task_id)
        if row is None:  # no lease row: nothing to win
            return ClaimResult(False, expected_fence, "")
        expired = row.get("lease_until") is not None and row["lease_until"] < datetime.now(
            UTC
        ).replace(tzinfo=None)
        if row["fence"] == expected_fence and (row["owner"] == "" or expired):
            row.update({"owner": claimant, "fence": expected_fence + 1, "lease_until": lease_until})
            return ClaimResult(True, row["fence"], claimant)
        return ClaimResult(False, row["fence"], row["owner"])

    async def give_back(self, task_id, holder, *, held_fence, fence) -> bool:
        row = self.rows.get(task_id)
        if row is not None and row["owner"] == holder and row["fence"] == held_fence:
            row.update({"owner": "", "fence": fence, "lease_until": None})
        return row is not None and row["owner"] == "" and row["fence"] == fence

    async def set_owner(self, task_id, *, fence, owner, lease_until, status) -> bool:
        row = self.rows.get(task_id)
        if row is None or row["fence"] != fence:
            return False
        row.update({"owner": owner, "lease_until": lease_until})
        return True

    async def delete(self, task_id: str) -> None:
        self.rows.pop(task_id, None)
        self.deleted.append(task_id)

    async def delete_held(self, task_id: str, holder: str, *, fence: int) -> bool:
        row = self.rows.get(task_id)
        if row is not None and row["owner"] == holder and row["fence"] == fence:
            await self.delete(task_id)
        return task_id not in self.rows


def _left_out(row: dict, left: Any) -> bool:
    """Whether `left` (`rows.LeftOut`) leaves the row out, as `rows.per_item_candidates`."""
    readers = row.get("readers")
    if left.readers is not None and readers and set(readers).isdisjoint(left.readers):
        return True
    set_id = int(row.get("item_set_id") or 0)
    labelled = bool(set_id) and not row.get("kept_person")
    return labelled and (left.every or set_id in left.sets)


def _addressed_to(row: dict) -> str:
    """The person a question task is for, as ClickHouse computes `q_addressed_to` from its
    brief; '' on every task of another kind."""
    if row.get("kind") != "question":
        return ""
    brief = row.get("brief") or "{}"
    return str((json.loads(brief) if isinstance(brief, str) else brief).get("addressed_to") or "")


class FakeRepo:
    """The repository surface the handlers use, over dicts. Version rows
    replace by key like ReplacingMergeTree FINAL would."""

    next_version = staticmethod(repo.next_version)

    async def server_version(self, floor=0):
        return max(repo.next_version(), int(floor) + 1)

    resolve_policy = staticmethod(repo.resolve_policy)
    create_key_digest = staticmethod(repo.create_key_digest)
    forget_inbox_row = staticmethod(repo.forget_inbox_row)

    def __init__(self) -> None:
        self.inboxes: dict[tuple[str, str], dict[str, Any]] = {}
        self.policies: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self.tasks: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.leases = FakeLeases()

    # inboxes
    async def fetch_inbox_row(self, org, inbox):
        row = self.inboxes.get((org, inbox))
        return None if row is None or row.get("is_deleted") else dict(row)

    def _live_inboxes(self, org):
        return [r for (o, _), r in self.inboxes.items() if o == org and not r.get("is_deleted")]

    async def list_inboxes(
        self, org, *, namespace=None, owner_agent=None, owners=None, poster="", limit=200
    ):
        rows = self._live_inboxes(org)
        if namespace:
            rows = [r for r in rows if r["owner_namespace"] == namespace]
        if owners is not None:
            rows = [
                r
                for r in rows
                if r["owner_namespace"] in owners or (poster and poster in r["posters"])
            ]
        return [dict(r) for r in sorted(rows, key=lambda r: r["inbox"])][:limit]

    async def inbox_owner_namespaces(self, org):
        return sorted({r["owner_namespace"] for r in self._live_inboxes(org)})

    async def insert_inbox_version(self, row):
        self.inboxes[(row["org"], row["inbox"])] = dict(row)

    # policies
    async def fetch_policies(self, org, inbox):
        return [
            dict(r)
            for (o, i, _, _), r in self.policies.items()
            if o == org and i == inbox and not r.get("is_deleted")
        ]

    async def insert_policy_version(self, row):
        self.policies[(row["org"], row["inbox"], row["poster"], row["kind"])] = dict(row)

    async def count_created_since(self, org, inbox, from_subject, kind, since):
        return sum(
            1
            for e in self.events
            if e["org"] == org
            and e["inbox"] == inbox
            and e["event"] == "created"
            and e["from_subject"] == from_subject
            and json.loads(e["patch"]).get("kind") == kind
        )

    # tasks
    async def fetch_task(self, org, task_id, *, inbox=""):
        row = self.tasks.get(str(task_id))
        if row is None or row["org"] != org or row.get("is_deleted"):
            return None
        return dict(row) if not inbox or row["inbox"] == inbox else None

    async def fetch_task_by_idempotency_key(self, org, inbox, subject, key):
        await asyncio.sleep(0)  # a racing create runs meanwhile
        for r in self.tasks.values():
            if (r["org"], r["inbox"], r["from_subject"], r.get("idempotency_key")) == (
                org,
                inbox,
                subject,
                key,
            ):
                return dict(r)
        return None

    async def insert_task_version(self, row):
        self.tasks[str(row["task_id"])] = dict(row)

    async def insert_created_task(self, row):
        # Storage dedups the key's create token: a second task under the key is dropped.
        prior = await self.fetch_task_by_idempotency_key(
            row["org"], row["inbox"], row["from_subject"], row["idempotency_key"]
        )
        if prior is not None:
            return prior
        await self.insert_task_version(row)
        return dict(row)

    async def list_tasks(
        self,
        org,
        *,
        inbox=None,
        namespace=None,
        statuses=None,
        kinds=None,
        exclude_kinds=None,
        posted_by=None,
        from_subject=None,
        owner=None,
        limit=100,
        fields=None,
        newest_first=False,
        for_me=None,
        left_out=None,
    ):
        rows = [r for r in self.tasks.values() if r["org"] == org and not r.get("is_deleted")]
        if left_out is not None:
            rows = [r for r in rows if not _left_out(r, left_out)]
        if for_me is not None:
            rows = [r for r in rows if _addressed_to(r) in ("", *for_me)]
        if inbox:
            rows = [r for r in rows if r["inbox"] == inbox]
        if statuses:
            rows = [r for r in rows if r["status"] in statuses]
        if kinds:
            rows = [r for r in rows if r["kind"] in kinds]
        if exclude_kinds:
            rows = [r for r in rows if r["kind"] not in exclude_kinds]
        if posted_by:
            rows = [r for r in rows if posted_by in (r["from_subject"], r.get("from_agent"))]
        if from_subject:
            rows = [r for r in rows if r["from_subject"] == from_subject]
        if owner:
            rows = [r for r in rows if r["owner"] == owner]
        if newest_first:
            rows.sort(key=lambda r: r["created_at"], reverse=True)
        else:
            rows.sort(key=lambda r: (r["priority"], r["created_at"]))
        out = [dict(r) for r in rows[:limit]]
        if fields:
            keep = set(fields) | {"org", "inbox", "task_id", "status", "version"}
            out = [{k: v for k, v in r.items() if k in keep} for r in out]
        return out

    async def claimable_candidates(
        self, org, inbox, *, kinds, now, limit, exclude_kinds=None, left_out=None
    ):
        rows = await self.list_tasks(
            org,
            inbox=inbox,
            statuses=["todo"],
            kinds=kinds,
            exclude_kinds=exclude_kinds,
            limit=limit,
            left_out=left_out,
        )
        return [r for r in rows if r.get("not_before") is None or r["not_before"] <= now]

    async def sweep_candidates(self, *, now, limit, refused):
        expired = [
            dict(r)
            for r in self.tasks.values()
            if r["status"] == "in_progress" and r.get("lease_until") and r["lease_until"] < now
        ]
        resume = [
            dict(r)
            for r in self.tasks.values()
            if r["status"] == "deferred" and r.get("resume_at") and r["resume_at"] <= now
        ]
        stale = []
        for r in self.tasks.values():
            if r["status"] != "triage":
                continue
            inbox = self.inboxes.get((r["org"], r["inbox"]))
            after = int((inbox or {}).get("triage_escalate_after_seconds") or 14_400)
            if r["created_at"] + timedelta(seconds=after) < now and "escalated_at" not in (
                r.get("outcome") or ""
            ):
                stale.append({**r, "after_s": after})
        return {"expired": expired, "resume": resume, "stale_triage": stale}

    async def lease_strays(self, *, before, terminal, limit, refused):
        # The todo and triage tasks with no lease row; no stray rows.
        missing = [
            {"task_id": tid, "org": r["org"], "inbox": r["inbox"], "fence": int(r["fence"])}
            for tid, r in self.tasks.items()
            if r["status"] in ("todo", "triage") and tid not in self.leases.rows
        ]
        return missing[:limit], []

    async def inbox_counts(self, org, *, namespace=None, inbox=None, me=()):
        out: dict[tuple[str, str, str, int], int] = {}
        for r in self.tasks.values():
            if r["org"] != org or r.get("is_deleted"):
                continue
            if inbox and r["inbox"] != inbox:
                continue
            if namespace and r["namespace"] != namespace:
                continue
            for_me = int(r["status"] != "blocked" or _addressed_to(r) in ("", *me))
            key = (r["inbox"], r["status"], r.get("blocked_on") or "", for_me)
            out[key] = out.get(key, 0) + 1
        return [
            {"inbox": i, "status": s, "blocked_on": b, "for_me": f, "n": n, "oldest": None}
            for (i, s, b, f), n in out.items()
        ]

    async def labelled_counts(
        self, org, *, namespace=None, inbox=None, me=(), readers=None, per_set=True
    ):
        out: dict[tuple[str, str, str, int, int, int], int] = {}
        for r in self.tasks.values():
            if r["org"] != org or not r.get("item_set_id"):
                continue
            names = r.get("readers") or ()
            hidden = int(readers is not None and bool(names) and not set(names) & set(readers))
            if r.get("kept_person") and not hidden:
                continue
            if (inbox and r["inbox"] != inbox) or (namespace and r["namespace"] != namespace):
                continue
            for_me = int(r["status"] != "blocked" or _addressed_to(r) in ("", *me))
            set_id = int(r["item_set_id"]) if per_set and not hidden else 0
            key = (r["inbox"], r["status"], r.get("blocked_on") or "", for_me, set_id, hidden)
            out[key] = out.get(key, 0) + 1
        return [
            {
                "inbox": i,
                "status": s,
                "blocked_on": b,
                "for_me": f,
                "item_set_id": k,
                "hidden": h,
                "n": n,
            }
            for (i, s, b, f, k, h), n in out.items()
        ]

    async def task_line_sets(self, org, pairs):
        return {
            tid: int(r["item_set_id"])
            for inbox, tid in pairs
            if (r := self.tasks.get(tid)) is not None
            and (r["org"], r["inbox"]) == (org, inbox)
            and r.get("item_set_id")
            and not r.get("kept_person")
        }

    # events
    async def insert_event(self, row):
        self.events.append(dict(row))

    async def task_history(
        self, org, task_id, *, inbox, since_seq=0, limit=500, consistent=False, keep
    ):
        rows = [
            e
            for e in self.events
            if e["org"] == org
            and e["inbox"] == inbox
            and e["task_id"] == str(task_id)
            and e["seq"] > since_seq
        ]
        return (await keep(rows))[:limit]

    async def events_since(
        self,
        org,
        *,
        since_seq,
        lag_s,
        warning_scope=None,
        inbox=None,
        from_subject=None,
        limit=200,
        keep,
    ):
        rows = [e for e in self.events if e["org"] == org and e["seq"] > since_seq]
        if inbox:
            rows = [e for e in rows if e["inbox"] == inbox]
        if from_subject:
            rows = [e for e in rows if e["from_subject"] == from_subject]
        kept = (await keep(rows))[:limit]
        if len(kept) == limit:
            return EventPage(kept, kept[-1]["seq"])
        return EventPage(kept, rows[-1]["seq"] if rows else since_seq)

    # principals
    service_accounts: list[dict[str, Any]] = []
    grants: list[dict[str, Any]] = []
    # The ledger: (subject, namespace, ts) of each call.
    calls: list[tuple[str, str, datetime]] = []

    async def list_service_accounts(self, org):
        return [dict(r) for r in self.service_accounts]

    async def list_grant_subjects(self, org):
        return [dict(r) for r in self.grants]

    async def subjects_seen(self, org, namespaces, *, lookback_days):
        seen: dict[str, datetime] = {}
        for subject, namespace, ts in self.calls:
            if namespace in namespaces and ts > seen.get(subject, datetime.min):
                seen[subject] = ts
        return seen

    async def lease_backend(self):
        return self.leases


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeRepo:
    fr = FakeRepo()
    patch_handlers(monkeypatch, "repo", fr)
    memory_claims(monkeypatch)
    monkeypatch.setattr("server.tasks.domain.cursors.LAG_SECONDS", -1)  # the fake has no replicas
    return fr


def _caller(namespace: str, agent: str = "-") -> dict[str, Any]:
    return {"org": ORG, "namespace": namespace, "agent": agent}


def gate_answers(
    monkeypatch: pytest.MonkeyPatch, verdict: Any, subject: str = "alice@example.com"
) -> list[tuple[str, Any]]:
    """The inbox handlers' caller holds a verified token for `subject` whose gate
    (`authz.CachedGate`) answers `verdict(namespace, role)`: True, False, or None for a
    refusal it could not verify. Returns the (namespace, role) pairs asked, in order."""
    from server.auth import authz
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    auth = AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=subject.startswith("sa:"),
    )
    asked: list[tuple[str, Any]] = []

    async def _verdict(self, namespace, required_role, *, administers_access=False):
        asked.append((namespace, required_role))
        return verdict(namespace, required_role)

    monkeypatch.setattr(inboxes, "current_auth", lambda: auth)
    patch_handlers(monkeypatch, "_caller_subject", lambda _org, fallback="": subject)
    monkeypatch.setattr(authz.CachedGate, "verdict", _verdict)
    return asked


async def _register(fake: FakeRepo, inbox: str = "private-bot", owner_ns: str = "private") -> Any:
    return await inboxes.handle_inbox_register(
        wire.InboxRegisterInput(
            **_caller(owner_ns, "admin"),
            inbox=inbox,
            owner_agent="private-bot",
            posters=["sa:public-bot"],
            accept_disclosure=["confidential", "internal"],
            default_lease_seconds=60,
            max_attempts=2,
            max_defers=2,
        )
    )


async def _post(fake: FakeRepo, **over: Any) -> Any:
    body: dict[str, Any] = {
        **_caller("public", "public-bot"),
        "inbox": "private-bot",
        "kind": "security_finding",
        "title": "UB in Parser",
        "brief": {"objective": "file it privately", "inputs": {"finding_id": "f-1"}},
        "disclosure": "confidential",
        "from_subject": "sa:public-bot",
    }
    body.update(over)
    return await transitions.handle_task_create(wire.TaskCreateInput(**body))


# ------------------------------------------------------------ registry


def test_every_task_and_inbox_op_is_registered_and_experimental() -> None:
    names = {
        "inbox.register",
        "inbox.list",
        "inbox.policy_set",
        "inbox.policy_list",
        "inbox.principals",
        "task.create",
        "task.accept",
        "task.pull",
        "task.claim",
        "task.heartbeat",
        "task.progress",
        "task.defer",
        "task.block",
        "task.unblock",
        "task.resume",
        "task.complete",
        "task.fail",
        "task.wont_do",
        "task.cancel",
        "task.reopen",
        "task.update",
        "task.reassign",
        "task.get",
        "task.list",
        "task.counts",
        "task.history",
        "task.updates",
    }
    assert names <= set(OPERATIONS_BY_NAME)
    assert {o.name for o in ops_task.OPERATIONS} == names
    for name in names:
        op = OPERATIONS_BY_NAME[name]
        assert op.maturity == "experimental"
        assert op in ALL_OPERATIONS
    # long polls declare their hold in the budget
    assert OPERATIONS_BY_NAME["task.pull"].budget_p99_ms >= wire.MAX_WAIT_SECONDS * 1000
    assert OPERATIONS_BY_NAME["task.updates"].budget_p99_ms >= wire.MAX_WAIT_SECONDS * 1000
    # reads are viewer + idempotent (the readonly toolset rule)
    for name in ("task.get", "task.list", "task.counts", "task.history", "task.updates"):
        assert OPERATIONS_BY_NAME[name].idempotent
        assert OPERATIONS_BY_NAME[name].required_role.name == "VIEWER"


# ------------------------------------------------------------ policy resolution


def test_resolve_policy_prefers_the_most_specific_row() -> None:
    rows = [
        {"poster": "*", "kind": "*", "mode": "review"},
        {"poster": "*", "kind": "gap", "mode": "auto"},
        {"poster": "sa:pub", "kind": "*", "mode": "deny"},
        {"poster": "sa:pub", "kind": "gap", "mode": "review"},
        {"poster": "pub-agent", "kind": "bug", "mode": "auto"},
    ]
    pick = lambda s, a, k: resolve_policy(rows, poster_subject=s, poster_agent=a, kind=k)  # noqa: E731
    assert pick("sa:pub", "pub-agent", "gap")["mode"] == "review"
    assert pick("sa:pub", "pub-agent", "bug")["mode"] == "deny"  # subject row beats agent row
    assert pick("", "pub-agent", "bug")["mode"] == "auto"
    assert pick("nobody", "x", "gap")["mode"] == "auto"
    assert pick("nobody", "x", "other")["mode"] == "review"
    assert resolve_policy([], poster_subject="a", poster_agent="b", kind="c") is None


def test_projection_keeps_identity_columns_and_drops_unknown_names() -> None:
    cols = repo._projection(["title", "drop table", "nope"], rows.TASK_COLS, rows.TASK_FIELDS)
    assert cols == (
        "title, org, inbox, task_id, status, version, kind, item_set_id, kept_person, readers"
    )
    assert repo._projection(None, rows.TASK_COLS, rows.TASK_FIELDS) == rows.TASK_COLS


def test_list_projection_reads_the_question_columns() -> None:
    """A list may name the computed question columns; a version insert never writes them."""
    cols = repo._projection(["q_addressed_to", "title"], rows.TASK_COLS, repo.TASK_READ_FIELDS)
    assert cols.startswith("q_addressed_to, title")
    assert "q_addressed_to" not in rows.TASK_FIELDS and "q_addressed_to" not in rows.TASK_COLS


# ------------------------------------------------------------ create + trust


@pytest.mark.asyncio
async def test_imported_claim_needs_review_even_from_the_owner(fake: FakeRepo) -> None:
    await _register(fake)
    incoming = wire.TaskCreateInput(
        **_caller("private", "private-bot"),
        inbox="private-bot",
        kind="todo",
        title="Pending work",
        idempotency_key="same-work",
    )
    first = await transitions.submit_task(incoming, require_review=True)
    assert first.created and first.task.status == "triage"
    assert not first.task.owner and first.task.lease_until is None
    assert first.task.attempt == 0 and first.task.fence == 0
    assert fake.events[-1]["to_status"] == "triage"
    retry = await transitions.submit_task(incoming, require_review=True)
    assert not retry.created and retry.task.task_id == first.task.task_id
    pull = wire.TaskPullInput(**_caller("private", "private-bot"), inbox="private-bot")
    assert not (await transitions.handle_task_pull(pull)).tasks


@pytest.mark.asyncio
async def test_a_foreign_poster_lands_in_triage_and_the_owner_lands_in_todo(fake: FakeRepo) -> None:
    await _register(fake)
    out = await _post(fake)
    assert out.created and out.task.status == "triage"
    assert out.next.startswith("status=triage") and "task.accept" in out.next
    assert out.task.namespace == "private"  # the inbox's owner namespace, not the poster's
    assert fake.events[-1]["event"] == "created" and fake.events[-1]["to_status"] == "triage"
    own = await transitions.handle_task_create(
        wire.TaskCreateInput(
            **_caller("private", "private-bot"),
            inbox="private-bot",
            kind="retry_gates",
            title="retry later",
            not_before=datetime.now(UTC) + timedelta(hours=2),
        )
    )
    assert own.task.status == "todo" and own.next == ""
    # scheduled for later: not offered to a pull yet
    pulled = await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller("private", "private-bot"), inbox="private-bot", limit=5)
    )
    assert pulled.tasks == []


@pytest.mark.asyncio
async def test_disclosure_gate_and_deny_policy_refuse_at_create(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(fake)
    with pytest.raises(HTTPException) as e:
        await _post(fake, disclosure="public_ok")
    assert e.value.status_code == 422
    await inboxes.handle_inbox_policy_set(
        wire.InboxPolicySetInput(
            **_caller("private", "admin"), inbox="private-bot", poster="sa:public-bot", mode="deny"
        )
    )
    with pytest.raises(HTTPException) as e:
        await _post(fake)
    assert e.value.detail["code"] == "TASK_POSTER_DENIED"
    # someone not listed as a poster and without the namespace is refused, with the answer
    # an unregistered inbox gets (a 403 would confirm it exists)
    fake.inboxes[(ORG, "private-bot")]["posters"] = []

    async def _no_scope(org, ns, *, write, hides_answer=True):
        return False

    patch_handlers(monkeypatch, "_in_scope", _no_scope)
    with pytest.raises(HTTPException) as e:
        await _post(fake)
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_required_evidence_is_a_shape_check_and_the_mode_is_the_owners(
    fake: FakeRepo,
) -> None:
    await _register(fake)
    await inboxes.handle_inbox_policy_set(
        wire.InboxPolicySetInput(
            **_caller("private", "admin"),
            inbox="private-bot",
            poster="sa:public-bot",
            kind="security_finding",
            mode="auto",
            require_evidence=["inputs.finding_id", "inputs.test"],
        )
    )
    with pytest.raises(HTTPException) as e:
        await _post(fake)
    assert e.value.detail["missing_evidence"] == ["inputs.test"]
    ok_brief = {"inputs": {"finding_id": "f-1", "test": "02999_x.sql"}}
    first = await _post(fake, brief=ok_brief)
    assert first.task.status == "todo"  # the owner said auto; loom does not second-guess it
    for _ in range(5):
        assert (await _post(fake, brief=ok_brief, title="another")).task.status == "todo"
    # and the mode never moves on its own: still exactly what the owner wrote
    policy = fake.policies[(ORG, "private-bot", "sa:public-bot", "security_finding")]
    assert policy["mode"] == "auto" and policy["set_by"] != "policy:promotion"


@pytest.mark.asyncio
async def test_idempotency_key_returns_the_first_task(fake: FakeRepo) -> None:
    await _register(fake)
    a = await _post(fake, idempotency_key="k1")
    b = await _post(fake, idempotency_key="k1", title="retried")
    assert a.created and not b.created and a.task.task_id == b.task.task_id


@pytest.mark.asyncio
async def test_another_posters_idempotency_key_stores_its_own_task(fake: FakeRepo) -> None:
    await _register(fake)
    fake.inboxes[(ORG, "private-bot")]["posters"] = ["sa:public-bot", "sa:other-bot"]
    a = await _post(fake, idempotency_key="k1", brief={"objective": "a's secret"})
    b = await _post(
        fake, idempotency_key="k1", from_subject="sa:other-bot", brief={"objective": "b's"}
    )
    assert a.created and b.created and a.task.task_id != b.task.task_id
    assert b.task.from_subject == "sa:other-bot" and b.task.brief == {"objective": "b's"}
    again = await _post(fake, idempotency_key="k1", from_subject="sa:other-bot")
    assert not again.created and again.task.task_id == b.task.task_id


@pytest.mark.asyncio
async def test_a_create_cut_off_before_its_lease_row_is_claimable_after_one_reconcile(
    fake: FakeRepo,
) -> None:
    """A create cut off after its task row: a retry writes no lease row (it reads a
    status it cannot hold), and the lease reconcile writes the missing one."""
    from server.tasks.app import sweep

    await _register(fake)
    a = await _post(fake, idempotency_key="k1")
    tid = a.task.task_id
    fake.leases.rows.pop(tid)
    await _post(fake, idempotency_key="k1")
    assert tid not in fake.leases.rows
    assert (
        await sweep.reconcile_leases(datetime.now(UTC).replace(tzinfo=None), limit=10, refused=[])
        == 1
    )
    assert fake.leases.rows[tid]["owner"] == "" and fake.leases.rows[tid]["fence"] == 0


@pytest.mark.asyncio
async def test_a_retried_create_writes_the_created_event_a_cut_off_create_left_out(
    fake: FakeRepo,
) -> None:
    await _register(fake)
    a = await _post(fake, idempotency_key="k1")
    tid = a.task.task_id
    first = fake.events.pop()
    assert first["event"] == "created"
    # A create cut off after its task row: the retry logs the created event it missed,
    # as the create would have, and only once.
    await _post(fake, idempotency_key="k1")
    await _post(fake, idempotency_key="k1")
    events = [e for e in fake.events if e["task_id"] == tid]
    assert [e["event"] for e in events] == ["created"]
    keep = ("from_status", "to_status", "actor", "agent", "from_subject", "fence")
    assert {k: events[0][k] for k in keep} == {k: first[k] for k in keep}
    # A claimed task is not a create's to finish.
    fake.events.clear()
    fake.tasks[tid].update(status="in_progress", fence=1)
    await _post(fake, idempotency_key="k1")
    assert fake.events == []


@pytest.mark.asyncio
async def test_a_backfilled_created_event_with_nothing_after_it_reaches_cursor_readers(
    fake: FakeRepo,
) -> None:
    # A reader whose cursor already passed the task's version must still be handed the
    # created event the retry writes, so it gets a fresh seq.
    await _register(fake)
    a = await _post(fake, idempotency_key="k1")
    fake.events.clear()
    cursor = await fake.server_version()
    await _post(fake, idempotency_key="k1")
    delivered, _ = await fake.events_since(
        ORG, since_seq=cursor, lag_s=0, keep=functools.partial(per_item.unlabelled, ORG)
    )
    assert [(e["event"], e["task_id"]) for e in delivered] == [("created", a.task.task_id)]


@pytest.mark.asyncio
async def test_a_create_that_lost_the_insert_race_leaves_the_event_to_the_winner(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The winner stored its task and is still running: it writes its own created event.
    await _register(fake)
    a = await _post(fake, idempotency_key="k1")
    fake.events.clear()

    async def missed(org, inbox, subject, key):
        return None  # the loser's lease ran out, so its lookup ran before the winner stored

    winner = dict(fake.tasks[a.task.task_id])

    async def lost(row):
        return dict(winner)

    monkeypatch.setattr(fake, "fetch_task_by_idempotency_key", missed)
    monkeypatch.setattr(fake, "insert_created_task", lost)
    b = await _post(fake, idempotency_key="k1", title="raced")
    assert not b.created and b.task.task_id == a.task.task_id
    assert fake.events == []


@pytest.mark.asyncio
async def test_a_backfilled_created_event_lands_before_the_events_logged_since(
    fake: FakeRepo,
) -> None:
    # The triaged task was accepted before the retry came: the created event it gets
    # lands the task in triage, ahead of the accept.
    await _register(fake)
    a = await _post(fake, idempotency_key="k1", title="new kind")
    assert a.task.status == "triage"
    fake.events.clear()
    await transitions.handle_task_accept(
        wire.TaskAcceptInput(**_caller("private", "private-bot"), task_id=a.task.task_id)
    )
    await _post(fake, idempotency_key="k1")
    events = sorted(fake.events, key=lambda e: e["seq"])
    assert [(e["event"], e["from_status"], e["to_status"]) for e in events] == [
        ("created", "", "triage"),
        ("accepted", "triage", "todo"),
    ]


@pytest.mark.asyncio
async def test_racing_creates_with_one_key_answer_with_the_task_that_landed(
    fake: FakeRepo,
) -> None:
    await _register(fake)
    # The key lookup yields, so without the key's lease both creates would
    # miss it before either stored its task.
    a, b = await asyncio.gather(
        _post(fake, idempotency_key="k1"), _post(fake, idempotency_key="k1", title="raced")
    )
    assert a.created and not b.created and b.task.task_id == a.task.task_id
    assert len(fake.tasks) == 1
    assert [e["task_id"] for e in fake.events] == [a.task.task_id]
    assert list(fake.leases.rows) == [a.task.task_id]


@pytest.mark.asyncio
async def test_a_create_whose_key_lease_is_held_or_unavailable_stores_nothing(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import leases
    from server.core.errors import PreconditionFailedError

    await _register(fake)

    async def still_held(name: str, **_: Any) -> None:
        return None  # another create kept the key past the wait

    monkeypatch.setattr(leases, "take", still_held)
    with pytest.raises(PreconditionFailedError):
        await _post(fake, idempotency_key="k1")

    async def keeper_down(name: str, **_: Any) -> None:
        raise leases.LeaseUnavailable("the lease store did not answer", operation=name)

    monkeypatch.setattr(leases, "take", keeper_down)
    with pytest.raises(leases.LeaseUnavailable) as e:
        await _post(fake, idempotency_key="k1")
    assert e.value.status_code == 503
    assert not fake.tasks and not fake.events
    # a create without a key takes no lease
    assert (await _post(fake)).created


# ------------------------------------------------------------ accept + promotion


@pytest.mark.asyncio
async def test_accept_moves_to_todo_and_a_poster_cannot_self_accept(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(fake)
    t = (await _post(fake)).task
    # the poster's own token: refused
    patch_handlers(
        monkeypatch, "_caller_subject", lambda _org, fallback="": fallback or "sa:public-bot"
    )
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_accept(
            wire.TaskAcceptInput(**_caller("private", "x"), task_id=t.task_id)
        )
    assert e.value.detail["code"] == "TASK_SELF_ACCEPT"
    # a person on the owner side: accepted, with an edit on the way in
    patch_handlers(
        monkeypatch, "_caller_subject", lambda _org, fallback="": fallback or "human:alice"
    )
    out = await transitions.handle_task_accept(
        wire.TaskAcceptInput(**_caller("private", "alice"), task_id=t.task_id, priority=1)
    )
    assert out.task.status == "todo" and out.task.priority == 1
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_accept(
            wire.TaskAcceptInput(**_caller("private", "alice"), task_id=t.task_id)
        )
    assert e.value.detail["code"] == "TASK_NOT_IN_TRIAGE"


@pytest.mark.asyncio
async def test_accept_refuses_constraints_that_take_the_brief_past_its_cap(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accept's `constraints` take the brief past the cap a create and an
    update hold it to, so an edit that sends the stored brief back would be refused; when
    the refusal moves the task or logs an event; or when constraints that fit are
    refused."""
    await _register(fake)
    # `{"objective":"…"}` is 16 bytes and `,"constraints":"ok"` 19 more: with "ok" the
    # accepted brief is exactly at the cap.
    text = "x" * (wire.TASK_OBJECT_MAX_BYTES - 16 - 19)
    t = (await _post(fake, brief={"objective": text})).task
    patch_handlers(
        monkeypatch, "_caller_subject", lambda _org, fallback="": fallback or "human:alice"
    )
    events = len(fake.events)
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_accept(
            wire.TaskAcceptInput(
                **_caller("private", "alice"), task_id=t.task_id, constraints="okk"
            )
        )
    assert e.value.status_code == 422
    assert e.value.detail["code"] == "VALIDATION_FAILED"
    assert e.value.detail["field"] == "constraints"
    assert e.value.detail["message"].startswith("with these constraints the brief is")
    assert fake.tasks[t.task_id]["status"] == "triage" and len(fake.events) == events
    out = await transitions.handle_task_accept(
        wire.TaskAcceptInput(**_caller("private", "alice"), task_id=t.task_id, constraints="ok")
    )
    assert out.task.status == "todo"
    assert out.task.brief == {"objective": text, "constraints": "ok"}
    # The stored brief is one an edit may send back whole.
    wire.TaskUpdateInput(
        **_caller("private", "alice"),
        task_id=t.task_id,
        if_match_version=out.task.version,
        brief=out.task.brief,
    )


@pytest.mark.asyncio
async def test_accept_names_a_stored_brief_already_past_its_cap(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accept with constraints on a brief with no room for even empty ones,
    stored past the cap or a few bytes under it, blames the constraints, which no shorter
    value would fit, or moves the task, when an accept without constraints does not move
    it, or when a brief past the cap only by the constraints the accept replaces refuses
    constraints that fit."""
    await _register(fake)
    t = (await _post(fake)).task
    big = {"objective": "x" * wire.TASK_OBJECT_MAX_BYTES}
    fake.tasks[t.task_id]["brief"] = json.dumps(big)
    patch_handlers(
        monkeypatch, "_caller_subject", lambda _org, fallback="": fallback or "human:alice"
    )
    events = len(fake.events)
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_accept(
            wire.TaskAcceptInput(**_caller("private", "alice"), task_id=t.task_id, constraints="")
        )
    assert e.value.status_code == 422 and e.value.detail["field"] == "constraints"
    assert e.value.detail["message"].startswith("even empty constraints take the brief to")
    assert "accept without constraints" in e.value.detail["message"]
    assert fake.tasks[t.task_id]["status"] == "triage" and len(fake.events) == events
    out = await transitions.handle_task_accept(
        wire.TaskAcceptInput(**_caller("private", "alice"), task_id=t.task_id)
    )
    assert out.task.status == "todo" and out.task.brief == big
    other = (await _post(fake)).task
    old = {"objective": "o", "constraints": "x" * wire.TASK_OBJECT_MAX_BYTES}
    fake.tasks[other.task_id]["brief"] = json.dumps(old)
    out = await transitions.handle_task_accept(
        wire.TaskAcceptInput(**_caller("private", "alice"), task_id=other.task_id, constraints="ok")
    )
    assert out.task.status == "todo" and out.task.brief == {"objective": "o", "constraints": "ok"}
    full = (await _post(fake)).task
    at_cap = {"objective": "x" * (wire.TASK_OBJECT_MAX_BYTES - len('{"objective":""}'))}
    assert wire.task_object_bytes(at_cap) == wire.TASK_OBJECT_MAX_BYTES
    fake.tasks[full.task_id]["brief"] = json.dumps(at_cap)
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_accept(
            wire.TaskAcceptInput(
                **_caller("private", "alice"), task_id=full.task_id, constraints="a"
            )
        )
    empty = wire.TASK_OBJECT_MAX_BYTES + len(',"constraints":""')
    assert e.value.detail["message"].startswith(
        f"even empty constraints take the brief to {empty} bytes"
    )
    assert fake.tasks[full.task_id]["status"] == "triage"


@pytest.mark.asyncio
async def test_a_task_and_an_inbox_stored_past_the_caps_still_serve(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bound of the inputs reaches a stored row: a task whose brief or outcome
    is past `TASK_OBJECT_MAX_BYTES`, as one stored before the bound, must still read, be
    claimed, finish and be reassigned with its brief whole, and an inbox that lists a
    poster name past `POSTER_MAX_CHARS` must still take that poster's posts."""
    await _register(fake)
    await inboxes.handle_inbox_register(
        wire.InboxRegisterInput(
            **_caller("public", "admin"),
            inbox="public-bot",
            owner_agent="public-reviewer",
            accept_disclosure=["public_ok", "internal", "confidential"],
        )
    )
    big = {"objective": "x" * wire.TASK_OBJECT_MAX_BYTES}
    owned = (await _post(fake, **_caller("private", "private-bot"), from_subject="")).task
    fake.tasks[owned.task_id]["brief"] = json.dumps(big)
    got = await reads.handle_task_get(
        wire.TaskGetInput(**_caller("private"), task_id=owned.task_id)
    )
    assert got.found and got.task.brief == big
    claimed = await transitions.handle_task_claim(
        wire.TaskClaimInput(**_caller("private", "bot-a"), task_id=owned.task_id)
    )
    assert claimed.task.status == "in_progress" and claimed.task.brief == big
    done = await transitions.handle_task_complete(
        wire.TaskCompleteInput(**_caller("private", "bot-a"), task_id=owned.task_id, fence=1)
    )
    assert done.task.status == "done" and done.task.brief == big
    fake.tasks[owned.task_id]["outcome"] = json.dumps(big)
    got = await reads.handle_task_get(
        wire.TaskGetInput(**_caller("private"), task_id=owned.task_id)
    )
    assert got.task.outcome == big

    poster = "sa:" + "p" * wire.POSTER_MAX_CHARS
    fake.inboxes[(ORG, "private-bot")]["posters"] = ["sa:public-bot", poster]
    patch_handlers(monkeypatch, "_caller_subject", lambda _org, fallback="": poster)
    posted = (await _post(fake, from_subject="")).task
    assert fake.tasks[posted.task_id]["from_subject"] == poster
    fake.tasks[posted.task_id]["brief"] = json.dumps(big)
    patch_handlers(
        monkeypatch, "_caller_subject", lambda _org, fallback="": fallback or "human:alice"
    )
    moved = await transitions.handle_task_reassign(
        wire.TaskReassignInput(
            **_caller("private", "alice"),
            task_id=posted.task_id,
            to_inbox="public-bot",
            reason="upstream",
        )
    )
    assert moved.task.status == "cancelled" and moved.replacement.brief == big


# ------------------------------------------------------------ claim, fence, lease


@pytest.mark.asyncio
async def test_pull_claims_once_and_owner_writes_need_the_fence(fake: FakeRepo) -> None:
    await _register(fake)
    t = (await _post(fake, **_caller("private", "private-bot"), from_subject="")).task
    assert t.status == "todo"
    a = await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller("private", "bot-a"), inbox="private-bot")
    )
    b = await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller("private", "bot-b"), inbox="private-bot")
    )
    assert len(a.tasks) == 1 and b.tasks == []
    claimed = a.tasks[0]
    assert claimed.status == "in_progress" and claimed.owner == "bot-a" and claimed.fence == 1
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_heartbeat(
            wire.TaskHeartbeatInput(**_caller("private", "bot-a"), task_id=t.task_id, fence=0)
        )
    assert e.value.detail["code"] == "TASK_FENCE_STALE"
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_progress(
            wire.TaskProgressInput(
                **_caller("private", "bot-b"), task_id=t.task_id, fence=1, note="hi"
            )
        )
    assert e.value.detail["code"] == "TASK_OWNED_ELSEWHERE"
    hb = await transitions.handle_task_heartbeat(
        wire.TaskHeartbeatInput(**_caller("private", "bot-a"), task_id=t.task_id, fence=1)
    )
    assert hb.task.lease_until is not None
    done = await transitions.handle_task_complete(
        wire.TaskCompleteInput(
            **_caller("private", "bot-a"), task_id=t.task_id, fence=1, outcome={"pr": 7}
        )
    )
    assert done.task.status == "done" and done.task.outcome == {"pr": 7}
    assert fake.leases.deleted == [t.task_id]
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_claim(
            wire.TaskClaimInput(**_caller("private", "bot-b"), task_id=t.task_id)
        )
    assert e.value.detail["code"] == "TASK_NOT_CLAIMABLE"


@pytest.mark.asyncio
async def test_a_draining_process_ends_a_long_pull(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopping pod answers its long polls at once, inside the shutdown
    window, instead of holding them until uvicorn cancels them."""
    import time

    await _register(fake)
    monkeypatch.setattr("server.core.readiness.draining", lambda: True)
    started = time.monotonic()
    out = await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller("private", "bot-a"), inbox="private-bot", wait_seconds=30)
    )
    assert out.tasks == [] and time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_a_pull_cancelled_after_its_claim_puts_the_task_back(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim won before the cancel is returned, so the task is not leased
    to a caller that never got the answer."""
    import asyncio

    await _register(fake)
    t = (await _post(fake, **_caller("private", "private-bot"), from_subject="")).task
    claim_one = transitions._claim_one
    won = asyncio.Event()

    async def slow_claim(*args: Any, **kwargs: Any) -> Any:
        got = await claim_one(*args, **kwargs)
        won.set()
        await asyncio.sleep(0.05)
        return got

    monkeypatch.setattr(transitions, "_claim_one", slow_claim)
    pull = asyncio.ensure_future(
        transitions.handle_task_pull(
            wire.TaskPullInput(**_caller("private", "bot-a"), inbox="private-bot")
        )
    )
    await won.wait()
    pull.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pull
    assert [e["event"] for e in fake.events][-2:] == ["claimed", "claim_returned"]
    monkeypatch.setattr(transitions, "_claim_one", claim_one)
    again = await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller("private", "bot-b"), inbox="private-bot")
    )
    assert [x.task_id for x in again.tasks] == [t.task_id] and again.tasks[0].owner == "bot-b"


@pytest.mark.asyncio
async def test_defer_block_unblock_wont_do_reopen_carry_reasons(fake: FakeRepo) -> None:
    await _register(fake)
    t = (await _post(fake, **_caller("private", "private-bot"), from_subject="")).task
    got = await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller("private", "bot"), inbox="private-bot")
    )
    fence = got.tasks[0].fence
    resume = datetime.now(UTC) + timedelta(hours=2)
    d = await transitions.handle_task_defer(
        wire.TaskDeferInput(
            **_caller("private", "bot"),
            task_id=t.task_id,
            fence=fence,
            reason="binary missing",
            resume_at=resume,
        )
    )
    assert d.task.status == "deferred" and d.task.reason == "binary missing" and d.task.owner == ""
    # a person resumes it ahead of resume_at; then park it again for the defer-cap check
    r0 = await transitions.handle_task_resume(
        wire.TaskResumeInput(
            **_caller("private", "alice"), task_id=t.task_id, note="binary is here"
        )
    )
    assert r0.task.status == "todo" and r0.task.resume_at is None and r0.task.reason == ""
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_resume(
            wire.TaskResumeInput(**_caller("private", "alice"), task_id=t.task_id)
        )
    assert e.value.detail["code"] == "TASK_NOT_DEFERRED"
    fake.tasks[t.task_id]["status"] = "deferred"
    # a second defer beyond max_defers (2) blocks on a human instead
    fake.tasks[t.task_id]["status"] = "todo"
    fake.tasks[t.task_id]["defer_count"] = 2
    d2 = await transitions.handle_task_defer(
        wire.TaskDeferInput(
            **_caller("private", "bot"), task_id=t.task_id, fence=0, reason="still missing"
        )
    )
    assert d2.task.status == "blocked" and d2.task.blocked_on == "human"
    u = await transitions.handle_task_unblock(
        wire.TaskUnblockInput(**_caller("private", "alice"), task_id=t.task_id, note="built it")
    )
    assert u.task.status == "todo" and u.task.blocked_on == ""
    b = await transitions.handle_task_block(
        wire.TaskBlockInput(
            **_caller("private", "bot"),
            task_id=t.task_id,
            fence=0,
            reason="need repro",
            blocked_on="sender",
        )
    )
    assert b.task.status == "blocked" and b.task.blocked_on == "sender"
    w = await transitions.handle_task_wont_do(
        wire.TaskWontDoInput(**_caller("private", "alice"), task_id=t.task_id, reason="not a bug")
    )
    assert w.task.status == "wont_do" and w.task.reason == "not a bug"
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_cancel(
            wire.TaskReasonInput(**_caller("private", "alice"), task_id=t.task_id, reason="x")
        )
    assert e.value.detail["code"] == "TASK_TERMINAL"
    r = await transitions.handle_task_reopen(
        wire.TaskReasonInput(**_caller("private", "alice"), task_id=t.task_id, reason="it is a bug")
    )
    assert r.task.status == "todo"
    events = [e["event"] for e in fake.events if e["task_id"] == t.task_id]
    assert events == [
        "created",
        "claimed",
        "deferred",
        "resumed",
        "blocked",
        "unblocked",
        "blocked",
        "wont_do",
        "reopened",
    ]


@pytest.mark.asyncio
async def test_update_needs_the_current_version_and_answers_with_the_row(fake: FakeRepo) -> None:
    await _register(fake)
    t = (await _post(fake)).task
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_update(
            wire.TaskUpdateInput(
                **_caller("private", "alice"), task_id=t.task_id, if_match_version=1, title="x"
            )
        )
    assert e.value.detail["code"] == "PRECONDITION_FAILED"
    assert e.value.detail["current_version"] == t.version
    out = await transitions.handle_task_update(
        wire.TaskUpdateInput(
            **_caller("private", "alice"),
            task_id=t.task_id,
            if_match_version=t.version,
            title="UB in Parser (confirmed)",
            brief={"objective": "file it", "constraints": "no public repro"},
        )
    )
    assert (
        out.task.title.endswith("(confirmed)")
        and out.task.brief["constraints"] == "no public repro"
    )
    assert out.task.version > t.version


@pytest.mark.asyncio
async def test_reassign_cancels_here_and_posts_a_child_there(fake: FakeRepo) -> None:
    await _register(fake)
    await inboxes.handle_inbox_register(
        wire.InboxRegisterInput(
            **_caller("public", "admin"),
            inbox="public-bot",
            owner_agent="public-reviewer",
            accept_disclosure=["public_ok", "internal", "confidential"],
        )
    )
    t = (await _post(fake)).task
    out = await transitions.handle_task_reassign(
        wire.TaskReassignInput(
            **_caller("private", "alice"),
            task_id=t.task_id,
            to_inbox="public-bot",
            reason="upstream",
        )
    )
    assert out.task.status == "cancelled"
    assert out.replacement.inbox == "public-bot" and out.replacement.parent_task_id == t.task_id
    assert out.replacement.status == "triage"  # the original poster is foreign there too


@pytest.mark.asyncio
async def test_a_reassign_into_an_inbox_the_caller_may_not_post_to_is_refused(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(fake)
    await inboxes.handle_inbox_register(
        wire.InboxRegisterInput(
            **_caller("public", "admin"),
            inbox="public-bot",
            owner_agent="public-reviewer",
            accept_disclosure=["public_ok", "internal", "confidential"],
        )
    )
    t = (await _post(fake)).task
    readable = {"private"}

    async def scoped(org, ns, *, write, hides_answer=True):
        return ns in readable and (not write or ns == "private")

    patch_handlers(monkeypatch, "_in_scope", scoped)

    async def reassign() -> None:
        await transitions.handle_task_reassign(
            wire.TaskReassignInput(
                **_caller("private", "alice"), task_id=t.task_id, to_inbox="public-bot", reason="r"
            )
        )

    # Read but no write there: refused as a poster, and the task stays where it is.
    readable.add("public")
    with pytest.raises(HTTPException) as e:
        await reassign()
    assert e.value.status_code == 403 and e.value.detail["code"] == "AUTH_INSUFFICIENT"
    assert [r["task_id"] for r in fake.tasks.values()] == [t.task_id]
    assert fake.tasks[t.task_id]["status"] == t.status
    # Not a poster there and no read on its namespace: the unregistered-name answer.
    readable.discard("public")
    with pytest.raises(HTTPException) as e:
        await reassign()
    del fake.inboxes[(ORG, "public-bot")]
    with pytest.raises(HTTPException) as unregistered:
        await reassign()
    assert e.value.status_code == unregistered.value.status_code == 404
    assert e.value.detail == unregistered.value.detail
    assert [r["task_id"] for r in fake.tasks.values()] == [t.task_id]
    assert fake.tasks[t.task_id]["status"] == t.status


@pytest.mark.asyncio
async def test_a_reassign_the_destination_refuses_leaves_the_task_in_place(
    fake: FakeRepo,
) -> None:
    await _register(fake)
    await inboxes.handle_inbox_register(
        wire.InboxRegisterInput(
            **_caller("public", "admin"),
            inbox="public-bot",
            owner_agent="public-reviewer",
            accept_disclosure=["public_ok", "internal", "confidential"],
        )
    )
    await inboxes.handle_inbox_policy_set(
        wire.InboxPolicySetInput(
            **_caller("public", "admin"), inbox="public-bot", poster="sa:public-bot", mode="deny"
        )
    )
    t = (await _post(fake)).task
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_reassign(
            wire.TaskReassignInput(
                **_caller("private", "alice"), task_id=t.task_id, to_inbox="public-bot", reason="r"
            )
        )
    assert e.value.detail["code"] == "TASK_POSTER_DENIED"
    got = await reads.handle_task_get(wire.TaskGetInput(**_caller("private"), task_id=t.task_id))
    assert got.task is not None and got.task.status == t.status  # not cancelled
    hist = await reads.handle_task_history(
        wire.TaskHistoryInput(**_caller("private"), task_id=t.task_id)
    )
    assert [ev.event for ev in hist.events] == ["created"]


# ------------------------------------------------------------ reads + cursor


@pytest.mark.asyncio
async def test_reads_answer_found_false_out_of_scope_and_the_cursor_advances(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(fake)
    t = (await _post(fake)).task
    got = await reads.handle_task_get(wire.TaskGetInput(**_caller("private"), task_id=t.task_id))
    assert got.found and got.task is not None
    hist = await reads.handle_task_history(
        wire.TaskHistoryInput(**_caller("private"), task_id=t.task_id)
    )
    assert hist.found and [e.event for e in hist.events] == ["created"]
    counts = await reads.handle_task_counts(
        wire.TaskCountsInput(**_caller("private"), inbox="private-bot")
    )
    assert [(c.inbox, c.status, c.n) for c in counts.counts] == [("private-bot", "triage", 1)]
    listed = await reads.handle_task_list(
        wire.TaskListInput(**_caller("private"), inbox="private-bot", fields=["title"])
    )
    assert listed.tasks[0]["title"] == "UB in Parser" and "brief" not in listed.tasks[0]
    record = await reads.handle_task_list(
        wire.TaskListInput(**_caller("private"), inbox="private-bot", posted_by="sa:public-bot")
    )
    assert [r["from_subject"] for r in record.tasks] == ["sa:public-bot"]
    none = await reads.handle_task_list(
        wire.TaskListInput(**_caller("private"), inbox="private-bot", posted_by="nobody")
    )
    assert none.tasks == []
    # the sender's cursor sees its own task's events and nothing else
    upd = await reads.handle_task_updates(
        wire.TaskUpdatesInput(**_caller("public", "public-bot"), from_subject="sa:public-bot")
    )
    assert [e.event for e in upd.events] == ["created"] and upd.next_seq == upd.events[-1].seq
    again = await reads.handle_task_updates(
        wire.TaskUpdatesInput(
            **_caller("public", "public-bot"), from_subject="sa:public-bot", since_seq=upd.next_seq
        )
    )
    assert again.events == [] and again.next_seq == upd.next_seq
    # out of scope: found=false, never a 403 that confirms the id

    async def _no_scope(org, ns, *, write, hides_answer=True):
        return False

    patch_handlers(monkeypatch, "_in_scope", _no_scope)
    got = await reads.handle_task_get(wire.TaskGetInput(**_caller("other"), task_id=t.task_id))
    assert not got.found and got.task is None
    hist = await reads.handle_task_history(
        wire.TaskHistoryInput(**_caller("other"), task_id=t.task_id)
    )
    assert not hist.found
    with pytest.raises(HTTPException) as e:
        await transitions.handle_task_accept(
            wire.TaskAcceptInput(**_caller("other", "x"), task_id=t.task_id)
        )
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_history_reads_a_task_past_one_calls_limit_from_since_seq(fake: FakeRepo) -> None:
    """A task holds more events than one call serves: the page says so, and `since_seq`
    set to the last seq a page listed reads the events after it."""
    await _register(fake)
    t = (await _post(fake)).task
    [created] = fake.events
    fake.events += [
        {**created, "event": "progress", "seq": created["seq"] + n, "note": f"step {n}"}
        for n in range(1, 1500)
    ]
    ask = {**_caller("private"), "task_id": t.task_id, "limit": 1000}
    first = await reads.handle_task_history(wire.TaskHistoryInput(**ask))
    assert len(first.events) == 1000 and first.truncated
    rest = await reads.handle_task_history(
        wire.TaskHistoryInput(**ask, since_seq=first.events[-1].seq)
    )
    assert len(rest.events) == 500 and not rest.truncated
    assert [e.seq for e in [*first.events, *rest.events]] == [e["seq"] for e in fake.events]
    # A page that fills its limit with the task's last event says there is no more.
    full = await reads.handle_task_history(
        wire.TaskHistoryInput(**ask, since_seq=fake.events[-1001]["seq"])
    )
    assert len(full.events) == 1000 and not full.truncated
    past = await reads.handle_task_history(
        wire.TaskHistoryInput(**ask, since_seq=fake.events[-1]["seq"])
    )
    assert past.found and past.events == [] and not past.truncated
    # The largest seq a read takes is the largest bigint; one past it is refused before
    # any store reads it.
    top = await reads.handle_task_history(wire.TaskHistoryInput(**ask, since_seq=2**63 - 1))
    assert top.found and top.events == []
    with pytest.raises(pydantic.ValidationError) as refused:
        wire.TaskHistoryInput(**ask, since_seq=2**63)
    [error] = refused.value.errors()
    assert (error["loc"], error["type"]) == (("since_seq",), "less_than_equal")


@pytest.mark.asyncio
async def test_inbox_list_and_policy_list(fake: FakeRepo) -> None:
    await _register(fake)
    await inboxes.handle_inbox_policy_set(
        wire.InboxPolicySetInput(
            **_caller("private", "admin"),
            inbox="private-bot",
            poster="sa:public-bot",
            mode="review",
        )
    )
    listed = await inboxes.handle_inbox_list(wire.InboxListInput(**_caller("private")))
    assert [i.inbox for i in listed.inboxes] == ["private-bot"]
    pol = await inboxes.handle_inbox_policy_list(
        wire.InboxPolicyListInput(**_caller("private"), inbox="private-bot")
    )
    assert [(p.poster, p.mode) for p in pol.policies] == [("sa:public-bot", "review")]
    removed = await inboxes.handle_inbox_policy_set(
        wire.InboxPolicySetInput(
            **_caller("private", "admin"),
            inbox="private-bot",
            poster="sa:public-bot",
            mode="review",
            remove=True,
        )
    )
    assert removed.removed
    pol = await inboxes.handle_inbox_policy_list(
        wire.InboxPolicyListInput(**_caller("private"), inbox="private-bot")
    )
    assert pol.policies == []


@pytest.mark.asyncio
async def test_inbox_list_everywhere_is_bound_before_its_limit(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `mine_everywhere`, the inboxes the caller may post to are chosen in the
    statement, before its limit: the owner namespaces the gate admits at writer, each asked
    once, and the posters lists that name the caller. So `limit` counts inboxes listed, and
    the answer is the same however many inboxes the caller cannot post to the org holds."""
    from server.operations.base import Role

    await _register(fake, inbox="b-team", owner_ns="team")
    await _register(fake, inbox="c-listed", owner_ns="elsewhere")
    await _register(fake, inbox="d-own", owner_ns="public")
    for row in fake.inboxes.values():
        row["posters"] = []
    fake.inboxes[(ORG, "c-listed")]["posters"] = ["alice@example.com"]
    asked = gate_answers(monkeypatch, lambda ns, role: ns == "team")
    listing = wire.InboxListInput(**_caller("public", "x"), mine_everywhere=True, limit=3)

    async def listed() -> list[str]:
        return [i.inbox for i in (await inboxes.handle_inbox_list(listing)).inboxes]

    shown = ["b-team", "c-listed", "d-own"]
    assert await listed() == shown
    first = sorted(asked)

    # Inboxes the caller cannot post to, sorting before and among its own, change nothing.
    for n in range(40):
        await _register(fake, inbox=f"a-hidden-{n:02d}", owner_ns=f"hidden-{n % 7}")
        fake.inboxes[(ORG, f"a-hidden-{n:02d}")]["posters"] = ["sa:other"]
    asked.clear()
    assert await listed() == shown
    assert first == [(ns, Role.WRITER) for ns in ("elsewhere", "public", "team")]
    assert len(asked) == len(set(asked)) == 3 + 7  # each owner namespace asked once
    listing = wire.InboxListInput(**_caller("public", "x"), mine_everywhere=True, limit=2)
    assert await listed() == shown[:2]


@pytest.mark.asyncio
async def test_admitted_reads_the_registry_and_derives_the_code_entries_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_admitted` asks the gate about each name once, every check inside one read of the
    repository registry and one derivation of the configured code entries, and yields the
    event loop every `_CHECKS_AT_ONCE` checks, which changes nothing it answers."""
    from types import SimpleNamespace

    from server.auth import authz, directory
    from server.auth.jwt import AuthInfo
    from server.code.domain.index import repos
    from server.operations.base import Role

    shared: set[tuple[int, int]] = set()
    asked: list[str] = []

    async def _verdict(self, namespace, required_role, *, administers_access=False):
        read, derived = directory.repositories_read(), repos._block()
        assert read is not None and derived is not None
        shared.add((id(read), id(derived)))
        asked.append(namespace)
        return namespace.endswith("0")

    yields: list[float] = []

    async def _sleep(delay: float) -> None:
        yields.append(delay)
        await asyncio.sleep(delay)

    monkeypatch.setattr(authz.CachedGate, "verdict", _verdict)
    monkeypatch.setattr(inboxes, "asyncio", SimpleNamespace(sleep=_sleep))
    auth = AuthInfo(
        subject="alice@example.com",
        org=ORG,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    gate = authz.CachedGate(auth, ORG, hides_answer=False)
    names = [f"ns-{n:03d}" for n in range(450)]
    admitted, platform = await inboxes._admitted(gate, [*names, *names[:10]], Role.WRITER)
    assert admitted == {name for name in names if name.endswith("0")}
    assert platform == set()
    assert asked == names  # each once, in order
    assert len(shared) == 1  # one registry read and one derivation for every check
    assert yields == [0] * (len(names) // inboxes._CHECKS_AT_ONCE)


@pytest.mark.asyncio
async def test_a_platform_grant_leaves_audit_rows_only_for_the_namespaces_answered(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator a platform grant admits leaves a `namespace.platform_access` row for
    each namespace the answer names, not for each its checks admitted: `inbox.list` with
    `mine_everywhere` for the owner namespaces of the inboxes it lists, and the picker for
    the owner namespace and the namespaces of the principals it shows."""
    from server.auth import authz
    from server.core import request_work
    from server.operations.base import Role

    for n in range(5):
        await _register(fake, inbox=f"t-{n}", owner_ns=f"team-{n}")
    fake.grants = [
        {"subject": f"p{n}@example.com", "namespace": f"team-{n}", "role": "writer"}
        for n in range(3)
    ]

    def _platform(namespace, role):
        # What the gate keeps for a platform grant's admission (`check_authorized`).
        request_work.note_platform_access(ORG, namespace)
        return True

    async def _row_reach(org, namespace, required_role=Role.VIEWER):
        return True  # the admin side on the inbox's owner namespace

    gate_answers(monkeypatch, _platform, subject="ops@example.com")
    monkeypatch.setattr(authz, "row_reach", _row_reach)
    listing = wire.InboxListInput(**_caller("team-0", "x"), mine_everywhere=True, limit=2)
    with request_work.bind(request_work.RequestWork()):
        out = await inboxes.handle_inbox_list(listing)
        kept = request_work.take_platform_access()
    assert [i.inbox for i in out.inboxes] == ["t-0", "t-1"]
    assert kept == [(ORG, "team-0"), (ORG, "team-1")]

    picker = wire.InboxPrincipalsInput(**_caller("team-0", "x"), inbox="t-0", limit=1)
    with request_work.bind(request_work.RequestWork()):
        answer = await inboxes.handle_inbox_principals(picker)
        kept = request_work.take_platform_access()
    assert [(p.subject, p.namespaces) for p in answer.principals] == [
        ("p0@example.com", ["team-0"])
    ]
    assert answer.truncated
    assert kept == [(ORG, "team-0")]


# ------------------------------------------------------------ principals (the poster picker)


@pytest.mark.asyncio
async def test_principals_come_from_the_directory_not_from_typing(fake: FakeRepo) -> None:
    await _register(fake)  # posters: ["sa:public-bot"]
    fake.service_accounts = [
        {
            "name": "public-bot",
            "sa_subject": "sa:public-bot",
            "namespaces": ["public"],
            "roles": ["writer"],
            "ns_roles": "{}",
            "kind": "service_account",
            "client": "clickgap",
            "created_by": "alice@example.com",
            "created_at": datetime(2026, 9, 1),
        },
        {
            "name": "private-bot",
            "sa_subject": "sa:private-bot-1a2b",
            "namespaces": [],
            "roles": [],
            "ns_roles": '{"private": "admin"}',
            "kind": "service_account",
            "client": "",
            "created_by": "alice@example.com",
            "created_at": datetime(2026, 9, 1),
        },
    ]
    fake.grants = [
        {"subject": "alice@example.com", "namespace": "private", "role": "admin"},
        {"subject": "alice@example.com", "namespace": "public", "role": "viewer"},
        {"subject": "bob@example.com", "namespace": "elsewhere", "role": "writer"},
    ]
    fake.calls = [
        ("sa:public-bot", "public", datetime(2026, 9, 20, 7, 0)),
        ("sa:public-bot", "public", datetime(2026, 9, 19)),
        ("ghost", "private", datetime(2026, 9, 1)),
    ]
    fake.inboxes[(ORG, "private-bot")]["posters"] = ["sa:public-bot", "forgotten@example.com"]

    out = await inboxes.handle_inbox_principals(
        wire.InboxPrincipalsInput(**_caller("private", "alice"), inbox="private-bot")
    )
    by = {p.subject: p for p in out.principals}
    # people first (by label), then service accounts, then the rest
    assert [p.kind for p in out.principals] == sorted(
        [p.kind for p in out.principals], key={"human": 0, "service_account": 1, "other": 2}.get
    )
    alice = by["alice@example.com"]
    assert (
        alice.kind == "human"
        and alice.can_already_post
        and alice.namespaces == ["private", "public"]
    )
    bob = by["bob@example.com"]
    assert bob.kind == "human" and not bob.can_already_post and not bob.listed
    pub = by["sa:public-bot"]
    assert pub.kind == "service_account" and pub.label == "public-bot" and pub.listed
    assert pub.last_seen == datetime(2026, 9, 20, 7, 0) and not pub.can_already_post
    prv = by["sa:private-bot-1a2b"]
    assert prv.can_already_post and prv.namespaces == ["private"]  # ns_roles admin on the owner ns
    # Seen calling in the namespace, with no grant of its own (a group's member, say).
    assert by["ghost"].kind == "human" and by["ghost"].last_seen == datetime(2026, 9, 1)
    assert by["ghost"].namespaces == []
    assert by["forgotten@example.com"].listed  # a listed poster the directory forgot still shows
    # a query narrows by subject or label
    narrowed = await inboxes.handle_inbox_principals(
        wire.InboxPrincipalsInput(**_caller("private", "alice"), inbox="private-bot", query="bot")
    )
    assert {p.subject for p in narrowed.principals} == {"sa:public-bot", "sa:private-bot-1a2b"}
    assert not narrowed.truncated


@pytest.mark.asyncio
async def test_principals_work_for_an_inbox_not_registered_yet(fake: FakeRepo) -> None:
    fake.grants = [{"subject": "alice@example.com", "namespace": "private", "role": "admin"}]
    out = await inboxes.handle_inbox_principals(
        wire.InboxPrincipalsInput(**_caller("private", "alice"), inbox="brand-new")
    )
    assert [p.subject for p in out.principals] == ["alice@example.com"]
    assert out.principals[0].can_already_post and not out.principals[0].listed


@pytest.mark.asyncio
async def test_principals_name_only_the_namespaces_the_caller_reads(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every person administers a namespace of their own, so the picker answers from what
    its caller reads: a grant or a bot's claim on a namespace it cannot read is left out,
    a principal known only through them is not listed, a call made in one dates no one,
    and `truncated` counts only the principals shown. A person seen calling in a namespace
    it reads is listed without a grant. A bot whose claim is `*` reads through its
    creator's grants and is listed where its creator is. A namespace whose reach cannot be
    read is left out and named in `degraded`."""
    from server.auth import authz
    from server.observability import degradations
    from server.operations.base import Role

    await _register(fake)  # owned by "private", posters ["sa:public-bot"]
    reach = {"private": True, "public": True, "hidden": False, "shaky": None}

    async def _row_reach(org, namespace, required_role=Role.VIEWER):
        return reach[namespace]  # the admin side on the inbox's owner namespace

    def _viewer(namespace, role):
        assert role == Role.VIEWER
        return reach[namespace]  # a `*` claim is never asked about: it names no namespace

    monkeypatch.setattr(authz, "row_reach", _row_reach)
    asked = gate_answers(monkeypatch, _viewer)
    bot = {"kind": "service_account", "client": "", "created_at": datetime(2026, 9, 1)}
    fake.service_accounts = [
        {
            **bot,
            "name": "hidden-bot",
            "sa_subject": "sa:hidden-bot-1",
            "namespaces": ["hidden"],
            "roles": ["writer"],
            "ns_roles": "{}",
            "created_by": "alice@example.com",
        },
        {
            **bot,
            "name": "mixed-bot",
            "sa_subject": "sa:mixed-bot-2",
            "namespaces": ["private", "hidden"],
            "roles": ["admin", "writer"],
            "ns_roles": '{"private": "writer", "hidden": "admin"}',
            "created_by": "alice@example.com",
        },
        {
            **bot,
            "name": "alice-bot",
            "sa_subject": "sa:alice-bot-3",
            "namespaces": ["*"],
            "roles": [],
            "ns_roles": "{}",
            "created_by": "Alice@example.com",
        },
        {
            **bot,
            "name": "carol-bot",
            "sa_subject": "sa:carol-bot-4",
            "namespaces": ["*"],
            "roles": [],
            "ns_roles": "{}",
            "created_by": "carol@example.com",
        },
        {
            **bot,
            "name": "granted-bot",
            "sa_subject": "sa:granted-bot-5",
            "namespaces": ["hidden"],
            "roles": ["admin"],
            "ns_roles": "{}",
            "created_by": "carol@example.com",
        },
        {
            **bot,
            "name": "seen-bot",
            "sa_subject": "sa:seen-bot-6",
            "namespaces": ["hidden"],
            "roles": ["writer"],
            "ns_roles": "{}",
            "created_by": "carol@example.com",
        },
    ]
    fake.grants = [
        {"subject": "alice@example.com", "namespace": "private", "role": "admin"},
        {"subject": "alice@example.com", "namespace": "hidden", "role": "viewer"},
        {"subject": "bob@example.com", "namespace": "public", "role": "writer"},
        {"subject": "carol@example.com", "namespace": "hidden", "role": "admin"},
        {"subject": "dave@example.com", "namespace": "shaky", "role": "writer"},
        {"subject": "sa:granted-bot-5", "namespace": "public", "role": "viewer"},
    ]
    fake.calls = [
        ("alice@example.com", "private", datetime(2026, 9, 10)),
        ("alice@example.com", "hidden", datetime(2026, 9, 25)),
        ("bob@example.com", "public", datetime(2026, 9, 20)),
        ("carol@example.com", "hidden", datetime(2026, 9, 21)),
        ("grace@example.com", "public", datetime(2026, 9, 15)),
        ("ghost@example.com", "hidden", datetime(2026, 9, 22)),
        ("sa:seen-bot-6", "public", datetime(2026, 9, 18)),
    ]

    async def principals(limit: int = 200) -> Any:
        return await inboxes.handle_inbox_principals(
            wire.InboxPrincipalsInput(
                **_caller("private", "alice"), inbox="private-bot", limit=limit
            )
        )

    degradations.begin()
    out = await principals()
    by = {p.subject: p for p in out.principals}
    assert set(by) == {
        "alice@example.com",
        "bob@example.com",
        "grace@example.com",
        "sa:mixed-bot-2",
        "sa:alice-bot-3",
        "sa:granted-bot-5",
        "sa:seen-bot-6",
        "sa:public-bot",
    }
    alice = by["alice@example.com"]
    assert (alice.namespaces, alice.roles) == (["private"], ["admin"])
    assert alice.last_seen == datetime(2026, 9, 10)  # its call in `hidden` dates nothing
    assert by["bob@example.com"].last_seen == datetime(2026, 9, 20)
    grace = by["grace@example.com"]
    assert (grace.namespaces, grace.last_seen) == ([], datetime(2026, 9, 15))
    mixed = by["sa:mixed-bot-2"]
    assert (mixed.namespaces, mixed.roles, mixed.can_already_post) == (
        ["private"],
        ["writer"],
        True,
    )
    mine = by["sa:alice-bot-3"]
    assert (mine.label, mine.namespaces, mine.can_already_post) == ("alice-bot", ["*"], False)
    # Its grant on `public` shows it; its claim, on `hidden` alone, is left out.
    granted = by["sa:granted-bot-5"]
    assert (granted.label, granted.namespaces, granted.roles) == (
        "granted-bot",
        ["public"],
        ["viewer"],
    )
    # Seen calling in `public`, it is listed under its name; its claim, on `hidden`
    # alone, names nothing.
    seen = by["sa:seen-bot-6"]
    assert (seen.label, seen.kind, seen.namespaces, seen.roles, seen.last_seen) == (
        "seen-bot",
        "service_account",
        [],
        [],
        datetime(2026, 9, 18),
    )
    assert by["sa:public-bot"].listed and by["sa:public-bot"].namespaces == []
    assert len(asked) == len(set(asked))  # each namespace asked once
    assert "identity: principals_unverified" in degradations.current()
    assert not out.truncated
    assert not (await principals(limit=len(by))).truncated
    assert (await principals(limit=len(by) - 1)).truncated


@pytest.mark.asyncio
async def test_principals_need_the_admin_side(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(fake)

    async def _refuse(org, ns, role, *, hides_answer=True):
        return False

    from server.auth import authz

    monkeypatch.setattr(authz, "row_in_scope", _refuse)
    with pytest.raises(HTTPException) as e:
        await inboxes.handle_inbox_principals(
            wire.InboxPrincipalsInput(**_caller("private", "alice"), inbox="private-bot")
        )
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_a_question_inbox_name_registers_only_as_its_namespaces_own(
    fake: FakeRepo,
) -> None:
    """A `questions-` name is the question inbox of the namespace it spells: another
    namespace cannot register it first and so refuse that namespace's questions."""
    with pytest.raises(HTTPException) as e:
        await _register(fake, inbox="questions-team", owner_ns="elsewhere")
    assert e.value.status_code == 422 and e.value.detail["field"] == "inbox"
    assert "questions-elsewhere" in e.value.detail["message"]
    assert not fake.inboxes
    registered = await _register(fake, inbox="questions-team", owner_ns="team")
    assert registered.created and registered.inbox.owner_namespace == "team"
    # Its owner edits it again; an inbox of another prefix is untouched by the rule.
    assert not (await _register(fake, inbox="questions-team", owner_ns="team")).created
    assert (await _register(fake, inbox="question-board", owner_ns="elsewhere")).created


async def test_another_namespaces_question_inbox_name_is_refused_alike_registered_or_not(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `questions-` name spells the namespace whose question inbox it is. Registering one
    of another namespace answers the same 422 whether or not that namespace registered it,
    and whether or not the caller reads it, so the answer tells an admin of one namespace
    nothing of which others exist or ask questions."""
    from server.auth import authz

    await _register(fake, inbox="questions-team", owner_ns="team")
    readable = {"elsewhere"}

    async def _scope(org: str, ns: str, role: Any, *, hides_answer: bool = True) -> bool:
        return ns in readable

    monkeypatch.setattr(authz, "row_in_scope", _scope)
    answers: set[str] = set()
    for reads_owner in (False, True):
        if reads_owner:
            readable.add("team")
        for name in ("questions-team", "questions-idle"):
            with pytest.raises(HTTPException) as e:
                await _register(fake, inbox=name, owner_ns="elsewhere")
            assert e.value.status_code == 422, (reads_owner, name, e.value.detail)
            answers.add(json.dumps(e.value.detail).replace(name, "<name>"))
    assert len(answers) == 1, answers
    assert set(fake.inboxes) == {(ORG, "questions-team")}
    assert fake.inboxes[(ORG, "questions-team")]["owner_namespace"] == "team"


async def test_a_namespace_edits_a_question_inbox_it_holds_under_another_name(
    fake: FakeRepo,
) -> None:
    """A `questions-` inbox a namespace holds under a name other than its own default (a
    row an earlier build wrote) stays its owner's to edit: the edit writes the call's
    settings and keeps the row's creator and creation time."""
    created_at = datetime(2000, 1, 1)
    fake.inboxes[(ORG, "questions-old")] = {
        "org": ORG,
        "inbox": "questions-old",
        "owner_agent": "old-bot",
        "owner_namespace": "elsewhere",
        "description": "an earlier build's row",
        "posters": [],
        "accept_disclosure": ["public_ok"],
        "default_lease_seconds": 1800,
        "max_attempts": 3,
        "max_defers": 5,
        "triage_escalate_after_seconds": 14_400,
        "webhook_url": "",
        "webhook_secret_ref": "",
        "created_by": "process:old-admin",
        "created_at": created_at,
        "updated_at": created_at,
        "version": 1,
        "is_deleted": 0,
    }
    edited = await _register(fake, inbox="questions-old", owner_ns="elsewhere")
    assert not edited.created and edited.inbox.owner_namespace == "elsewhere"
    stored = fake.inboxes[(ORG, "questions-old")]
    updated_at, version = stored.pop("updated_at"), stored.pop("version")
    assert stored == {
        "org": ORG,
        "inbox": "questions-old",
        "owner_agent": "private-bot",
        "owner_namespace": "elsewhere",
        "description": "",
        "posters": ["sa:public-bot"],
        "accept_disclosure": ["confidential", "internal"],
        "default_lease_seconds": 60,
        "max_attempts": 2,
        "max_defers": 2,
        "triage_escalate_after_seconds": 14_400,
        "webhook_url": "",
        "webhook_secret_ref": "",
        "created_by": "process:old-admin",
        "created_at": created_at,
        "is_deleted": 0,
    }
    assert updated_at > created_at and version > 1


async def test_a_namespaces_own_question_inbox_name_held_elsewhere_is_a_conflict(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two namespaces whose names map to one question inbox: the one that registered it
    holds it, and the other's registration of its own default name is the conflict any
    name another namespace holds gets, naming no owner it cannot read. Nothing is
    written."""
    from server.auth import authz
    from server.tasks.domain.questions import QUESTION_INBOX_PREFIX, default_inbox

    hashed = "a" * 130
    name = default_inbox(hashed)
    twin = name.removeprefix(QUESTION_INBOX_PREFIX)
    assert default_inbox(twin) == name != QUESTION_INBOX_PREFIX + hashed
    assert (await _register(fake, inbox=name, owner_ns=hashed)).created
    held = dict(fake.inboxes[(ORG, name)])

    async def _scope(org: str, ns: str, role: Any, *, hides_answer: bool = True) -> bool:
        return ns == twin

    monkeypatch.setattr(authz, "row_in_scope", _scope)
    with pytest.raises(HTTPException) as e:
        await _register(fake, inbox=name, owner_ns=twin)
    assert e.value.status_code == 409
    assert e.value.detail == {
        "code": "INBOX_OWNED_ELSEWHERE",
        "message": f"inbox {name!r} is owned by another namespace",
    }
    assert fake.inboxes == {(ORG, name): held}


async def test_an_inbox_owned_elsewhere_names_its_owner_only_to_its_readers(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registering a name another namespace owns is a conflict; the owner is named
    only to a caller who may read it, as every other inbox path hides it."""
    from server.auth import authz

    await _register(fake)
    readable: set[str] = set()

    async def _scope(org, ns, role, *, hides_answer=True):
        return ns in readable

    monkeypatch.setattr(authz, "row_in_scope", _scope)
    with pytest.raises(HTTPException) as e:
        await _register(fake, owner_ns="elsewhere")
    assert e.value.status_code == 409
    assert e.value.detail == {
        "code": "INBOX_OWNED_ELSEWHERE",
        "message": "inbox 'private-bot' is owned by another namespace",
    }

    readable.add("private")
    with pytest.raises(HTTPException) as e:
        await _register(fake, owner_ns="elsewhere")
    assert e.value.status_code == 409
    assert e.value.detail == {
        "code": "INBOX_OWNED_ELSEWHERE",
        "message": "inbox 'private-bot' is owned by namespace 'private'",
    }


# ------------------------------------------------------------ sweeper


@pytest.mark.asyncio
async def test_sweep_returns_expired_leases_resumes_deferred_and_escalates_triage(
    fake: FakeRepo,
) -> None:
    await _register(fake)
    t = (await _post(fake, **_caller("private", "private-bot"), from_subject="")).task
    got = await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller("private", "bot"), inbox="private-bot")
    )
    assert got.tasks[0].attempt == 1
    fake.tasks[t.task_id]["lease_until"] = datetime(2000, 1, 1)
    counts = await sweep.sweep_once()
    assert counts["expired"] == 1 and fake.tasks[t.task_id]["status"] == "todo"
    # attempt 2 of max_attempts 2 → blocked on a human when it expires again
    got = await transitions.handle_task_pull(
        wire.TaskPullInput(**_caller("private", "bot"), inbox="private-bot")
    )
    assert got.tasks[0].attempt == 2 and got.tasks[0].fence == 2
    fake.tasks[t.task_id]["lease_until"] = datetime(2000, 1, 1)
    counts = await sweep.sweep_once()
    assert counts["blocked"] == 1 and fake.tasks[t.task_id]["blocked_on"] == "human"
    # deferred past resume_at → todo
    d = (await _post(fake, **_caller("private", "private-bot"), from_subject="", title="d")).task
    fake.tasks[d.task_id].update({"status": "deferred", "resume_at": datetime(2000, 1, 1)})
    counts = await sweep.sweep_once()
    assert counts["resumed"] == 1 and fake.tasks[d.task_id]["status"] == "todo"
    # stale triage escalated exactly once
    s = (await _post(fake, title="s")).task
    fake.tasks[s.task_id]["created_at"] = datetime(2000, 1, 1)
    assert (await sweep.sweep_once())["escalated"] == 1
    assert (await sweep.sweep_once())["escalated"] == 0
    assert fake.events[-1]["event"] == "triage_escalated"


# ------------------------------------------------------------ lease backends


class StubCH:
    def __init__(self) -> None:
        self.execute_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_one_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_one_returns: list[dict[str, Any] | None] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.raise_on_execute: Exception | None = None

    async def query_one(self, sql, params=None):
        self.query_one_calls.append((sql, params or {}))
        return self.query_one_returns.pop(0) if self.query_one_returns else None

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def execute(self, sql, params=None):
        self.execute_calls.append((sql, params or {}))
        if self.raise_on_execute is not None:
            raise self.raise_on_execute

    async def insert(self, table, rows, settings=None):
        self.insert_calls.append((table, rows, settings or {}))


@pytest.mark.asyncio
async def test_keeper_leases_are_a_strict_mode_cas_with_read_back() -> None:
    ch = StubCH()
    leases = KeeperLeases(ch)
    until = datetime(2030, 1, 1)
    ch.query_one_returns = [{"owner": "a", "fence": 1}]
    won = await leases.try_claim("t1", "a", expected_fence=0, lease_until=until)
    assert won.won and won.fence == 1
    sql, params = ch.execute_calls[-1]
    assert "keeper_map_strict_mode = 1" in sql and "fence = fence + 1" in sql
    assert params["fence"] == 0 and "owner = ''" in sql
    # the loser: Keeper says Bad version → lost, no raise
    ch.raise_on_execute = RuntimeError(
        "Code: 999. Coordination::Exception: Transaction failed (Bad version)"
    )
    ch.query_one_returns = [{"owner": "a", "fence": 1}]
    lost = await leases.try_claim("t1", "b", expected_fence=0, lease_until=until)
    assert not lost.won and lost.owner == "a"
    # the silent loser: no error, but the row says someone else
    ch.raise_on_execute = None
    ch.query_one_returns = [{"owner": "a", "fence": 1}]
    lost = await leases.try_claim("t1", "b", expected_fence=0, lease_until=until)
    assert not lost.won
    # any other error propagates
    ch.raise_on_execute = RuntimeError("Code: 60. DB::Exception: Table does not exist")
    with pytest.raises(RuntimeError):
        await leases.try_claim("t1", "b", expected_fence=0, lease_until=until)
    ch.raise_on_execute = None
    ch.query_one_returns = [{"owner": "a", "fence": 1}]
    assert await leases.set_owner("t1", fence=1, owner="a", lease_until=until, status="in_progress")
    await leases.delete("t1")
    assert "DELETE WHERE task_id" in ch.execute_calls[-1][0]


@pytest.mark.asyncio
async def test_lease_backend_is_keeper() -> None:
    repo.reset_lease_backend()
    try:
        assert (await repo.lease_backend(ch=StubCH())).name == "keeper"
    finally:
        repo.reset_lease_backend()


def test_a_made_up_task_id_reads_as_not_found_not_as_a_parse_error() -> None:
    assert rows.is_uuid("3862f1e8-b0aa-485f-aa34-1dabf2668fc8")
    assert not rows.is_uuid("x") and not rows.is_uuid("") and not rows.is_uuid(None)


@pytest.mark.asyncio
async def test_fetch_task_and_history_skip_clickhouse_for_a_non_uuid() -> None:
    ch = StubCH()
    assert await repo.fetch_task(ORG, "nope", ch=ch) is None
    assert (
        await repo.task_history(ORG, "nope", inbox="work", keep=per_item.every_event, ch=ch) == []
    )
    assert ch.execute_calls == [] and ch.insert_calls == []


TASK = "3862f1e8-b0aa-485f-aa34-1dabf2668fc8"


def _stored_events(*kinds: tuple[int, str]) -> RecordingCH:
    """A ClickHouse holding one task's events in the inbox `work`, (seq, event) each,
    that answers the history read (the inbox's, `seq > since`, by seq, up to its limit)
    and the count of the inbox's created events at or before a seq."""
    held = [{"org": ORG, "inbox": "work", "task_id": TASK, "seq": s, "event": e} for s, e in kinds]
    ch = RecordingCH()

    def created(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        mine = [r for r in held if r["inbox"] == params["inbox"]]
        return [{"n": sum(r["event"] == "created" and r["seq"] <= params["seq"] for r in mine)}]

    def page(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        after = [r for r in held if r["inbox"] == params["inbox"] and r["seq"] > params["since"]]
        return after[: params["limit"]]

    ch.on("SELECT count() AS n FROM loom.task_events", created)
    ch.on("FROM loom.task_events", page)
    return ch


@pytest.mark.asyncio
async def test_history_reads_after_since_seq_with_only_the_tasks_first_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pages of a task's history, each read from the last seq of the one before, hold
    what one read of the whole history holds: a second created event a backfill stored is
    left out of every page, and a page that lost it is read on to its limit."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    held = [(1, "created"), (2, "accepted"), (3, "created"), (4, "claimed"), (5, "progress")]
    ch = _stored_events(*held)
    whole = await repo.task_history(ORG, TASK, inbox="work", keep=per_item.every_event, ch=ch)
    assert [r["seq"] for r in whole] == [1, 2, 4, 5]
    [read] = ch.statements("FROM loom.task_events")
    assert "seq > {since:UInt64}" in read.sql and read.params["since"] == 0
    # The read keeps to the task's inbox, a prefix of the table's key with `org`.
    assert "inbox = {inbox:String}" in read.sql and read.params["inbox"] == "work"
    assert await repo.task_history(ORG, TASK, inbox="other", keep=per_item.every_event, ch=ch) == []
    # The first page lost seq 3 and read on from there to fill its limit.
    ch.calls.clear()
    first = await repo.task_history(
        ORG, TASK, inbox="work", limit=3, keep=per_item.every_event, ch=ch
    )
    assert [r["seq"] for r in first] == [1, 2, 4]
    assert [s.params["since"] for s in ch.statements("FROM loom.task_events")] == [0, 3]
    rest = await repo.task_history(
        ORG, TASK, inbox="work", since_seq=4, keep=per_item.every_event, ch=ch
    )
    assert [r["seq"] for r in [*first, *rest]] == [r["seq"] for r in whole]
    # A page that starts past the first creation leaves out the second.
    ch.calls.clear()
    after = await repo.task_history(
        ORG, TASK, inbox="work", since_seq=2, keep=per_item.every_event, ch=ch
    )
    assert [r["seq"] for r in after] == [4, 5]
    [count] = ch.statements("SELECT count() AS n")
    assert count.params == {"org": ORG, "inbox": "work", "tid": TASK, "seq": 2}
    # One that starts before the task's first event keeps its created event.
    later = _stored_events(*((s + 10, e) for s, e in held))
    from_before = await repo.task_history(
        ORG, TASK, inbox="work", since_seq=5, keep=per_item.every_event, ch=later
    )
    assert [r["seq"] for r in from_before] == [11, 12, 14, 15]
    # A page that holds no created event asks no count.
    ch.calls.clear()
    assert [
        r["seq"]
        for r in await repo.task_history(
            ORG, TASK, inbox="work", since_seq=3, keep=per_item.every_event, ch=ch
        )
    ] == [4, 5]
    assert ch.statements("SELECT count() AS n") == []


@pytest.mark.asyncio
async def test_inbox_and_policy_reads_are_sequentially_consistent() -> None:
    """An admin registers an inbox and sets a policy in the next request; the
    read must see the write on any replica (Cloud can answer 404 otherwise)."""
    ch = StubCH()
    ch.query_all_returns = [[]]
    await repo.fetch_inbox(ORG, "x", ch=ch)
    await repo.list_inboxes(ORG, ch=ch)
    await repo.fetch_policies(ORG, "x", ch=ch)
    reads = ch.query_one_calls + ch.query_all_calls
    assert len(reads) == 3, reads
    for sql, _ in reads:
        assert "select_sequential_consistency = 1" in sql, sql


def test_next_version_is_strictly_increasing_and_json_safe() -> None:
    a, b, c = repo.next_version(), repo.next_version(), repo.next_version()
    assert a < b < c
    # rides the wire as a JSON number: a JavaScript client must not round it
    assert c < repo.JS_SAFE_INTEGER
    assert c > 1_700_000_000_000_000  # microseconds, not seconds or millis


# ------------------------------------------------------------ inbox existence


@pytest.mark.asyncio
async def test_a_foreign_inbox_reads_exactly_like_an_unknown_one(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reads addressed by inbox name answer a caller who may not read the
    owner namespace with the same 404 an unregistered name gets — a 403
    there would confirm the inbox exists."""
    await _register(fake)

    async def _no_scope(org, ns, *, write, hides_answer=True):
        return False

    patch_handlers(monkeypatch, "_in_scope", _no_scope)
    who = _caller("public", "eve")
    calls = {
        "task.list": lambda name: reads.handle_task_list(wire.TaskListInput(**who, inbox=name)),
        "task.counts": lambda name: reads.handle_task_counts(
            wire.TaskCountsInput(**who, inbox=name)
        ),
        "task.updates": lambda name: reads.handle_task_updates(
            wire.TaskUpdatesInput(**who, inbox=name)
        ),
        "inbox.policy_list": lambda name: inboxes.handle_inbox_policy_list(
            wire.InboxPolicyListInput(**who, inbox=name)
        ),
    }
    for op, call in calls.items():
        seen = []
        for name in ("private-bot", "no-such-inbox"):
            with pytest.raises(HTTPException) as e:
                await call(name)
            detail = dict(e.value.detail)
            detail["message"] = detail["message"].replace(repr(name), "<inbox>")
            seen.append((e.value.status_code, detail))
        assert seen[0] == seen[1], op
        assert seen[0][0] == 404, op


@pytest.mark.asyncio
async def test_an_inbox_the_caller_cannot_read_answers_as_unregistered(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """policy_set, pull and principals address an inbox by its guessable name: a caller who
    cannot read its owner namespace gets the unregistered answer, never a 403 that says the
    inbox exists."""
    await _register(fake)

    async def _foreign(org, ns, *, write, hides_answer=True):
        return ns != "private"

    async def _admin_elsewhere(org, ns, role, *, hides_answer=True):
        return ns != "private"

    from server.auth import authz

    patch_handlers(monkeypatch, "_in_scope", _foreign)
    monkeypatch.setattr(authz, "row_in_scope", _admin_elsewhere)
    for call in (
        inboxes.handle_inbox_policy_set(
            wire.InboxPolicySetInput(
                **_caller("other", "x"), inbox="private-bot", poster="sa:x", mode="auto"
            )
        ),
        transitions.handle_task_pull(
            wire.TaskPullInput(**_caller("other", "x"), inbox="private-bot")
        ),
    ):
        with pytest.raises(HTTPException) as e:
            await call
        assert e.value.status_code == 404
    out = await inboxes.handle_inbox_principals(
        wire.InboxPrincipalsInput(**_caller("other", "x"), inbox="private-bot")
    )
    assert not any(p.listed for p in out.principals)


@pytest.mark.asyncio
async def test_a_stranger_posting_to_an_inbox_is_told_it_does_not_exist(
    fake: FakeRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller who may neither post to an inbox nor read its owner namespace gets the
    answer an unregistered name gets; one who can read it but not post gets the 403."""
    await _register(fake)

    async def _no_scope(org, ns, *, write, hides_answer=True):
        return False

    patch_handlers(monkeypatch, "_in_scope", _no_scope)
    with pytest.raises(HTTPException) as stranger:
        await _post(fake, from_subject="sa:stranger", **_caller("other", "stranger"))
    with pytest.raises(HTTPException) as absent:
        await _post(fake, inbox="no-such-inbox", from_subject="sa:stranger")
    assert stranger.value.status_code == 404 == absent.value.status_code


@pytest.mark.asyncio
async def test_the_poster_listing_matches_the_token_subject_never_an_agent_label(
    fake: FakeRepo,
) -> None:
    """`posted_by_me` reads across the org, so a subject that spells another poster's
    agent label does not get that poster's tasks."""
    from server.auth import context
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    await _register(fake)
    await _post(fake)  # from_subject sa:public-bot, agent label public-bot

    async def mine(subject: str) -> list[str]:
        auth = AuthInfo(
            subject=subject,
            org=ORG,
            namespaces=("public",),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
        context.set_current_auth(auth)
        try:
            out = await reads.handle_task_list(
                wire.TaskListInput(**_caller("public"), posted_by_me=True)
            )
        finally:
            context.set_current_auth(None)
        return [t["from_subject"] for t in out.tasks]

    assert await mine("public-bot") == []
    assert await mine("sa:public-bot") == ["sa:public-bot"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
@pytest.mark.asyncio
async def test_the_subject_filter_never_matches_an_agent_label_on_clickhouse() -> None:
    setup = [
        clickhouse_local.ddl("tasks"),
        "INSERT INTO loom.tasks (org, inbox, task_id, from_agent, from_subject, version)"
        " VALUES ('o', 'ops', generateUUIDv4(), 'public-bot', 'sa:public-bot', 1)",
    ]

    class _Local:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            return clickhouse_local.run(setup, sql, params)

    none = rows.NONE_LEFT_OUT
    assert await repo.list_tasks("o", from_subject="public-bot", left_out=none, ch=_Local()) == []
    assert len(await repo.list_tasks("o", posted_by="public-bot", left_out=none, ch=_Local())) == 1


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
@pytest.mark.asyncio
async def test_the_postable_listing_binds_its_owners_and_poster_on_clickhouse() -> None:
    setup = [
        clickhouse_local.ddl("task_inboxes"),
        "INSERT INTO loom.task_inboxes (org, inbox, owner_namespace, posters, version) VALUES"
        " ('o', 'a-hidden', 'hidden', ['sa:other'], 1),"
        " ('o', 'b-team', 'team', [], 1),"
        " ('o', 'c-listed', 'elsewhere', ['alice'], 1),"
        " ('o', 'd-gone', 'team', [], 1), ('o', 'd-gone', 'team', [], 2),"
        " ('p', 'e-other-org', 'team', ['alice'], 1)",
        "INSERT INTO loom.task_inboxes (org, inbox, owner_namespace, version, is_deleted)"
        " VALUES ('o', 'd-gone', 'team', 3, 1)",
    ]

    class _Local:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            return clickhouse_local.run(setup, sql, params)

    async def listed(**kw: Any) -> list[str]:
        return [r["inbox"] for r in await repo.list_inboxes("o", ch=_Local(), **kw)]

    assert await repo.inbox_owner_namespaces("o", ch=_Local()) == ["elsewhere", "hidden", "team"]
    assert await listed(owners=["team"], poster="alice") == ["b-team", "c-listed"]
    assert await listed(owners=["team"]) == ["b-team"]
    assert await listed(owners=[], poster="alice") == ["c-listed"]
    assert await listed(owners=["team"], poster="alice", limit=1) == ["b-team"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed")
@pytest.mark.asyncio
async def test_the_ledger_dates_only_calls_in_the_namespaces_named_on_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only calls that succeeded, in the namespaces named, in the window, of the org, by a
    subject, and not a worker's replay, count: a refusal's row is filed under the
    namespace the call named. A call whose row carries labels counts only when the
    request is served them."""
    from server.core import audit_label, request_work
    from server.core.sql_literal import sql_string

    served = sql_string(
        json.dumps({"row_labels": [{"namespace": "public~derived", "label_set_id": 7}]})
    )
    other = sql_string(
        json.dumps({"row_labels": [{"namespace": "public~derived", "label_set_id": 8}]})
    )
    columns = "ts, org, namespace, agent, subject, kind, success, row_labels"
    setup = [
        clickhouse_local.ddl("agent_events"),
        clickhouse_local.ddl("agent_events_private"),
        f"INSERT INTO loom.agent_events ({columns}) VALUES"
        " (now() - toIntervalDay(2), 'o', 'public', 'a', 'bob', 'op', 1, ''),"
        " (now() - toIntervalDay(1), 'o', 'hidden', 'a', 'bob', 'op', 1, ''),"
        " (now() - toIntervalHour(1), 'o', 'public', 'a', 'bob', 'worker', 1, ''),"
        " (now() - toIntervalHour(3), 'o', 'public', 'a', 'bob', 'op', 0, ''),"
        f" (now() - toIntervalHour(2), 'o', 'public', 'a', 'bob', 'op', 1, {other}),"
        f" (now() - toIntervalDay(1), 'o', 'public', 'a', 'carol', 'op', 1, {served}),"
        f" (now() - toIntervalDay(1), 'o', 'public', 'a', 'dave', 'op', 1, {other}),"
        " (now() - toIntervalDay(1), 'o', 'public', 'a', 'eve', 'op', 0, ''),"
        " (now() - toIntervalDay(40), 'o', 'public', 'a', 'old', 'op', 1, ''),"
        " (now() - toIntervalDay(3), 'o', 'public', 'a', '', 'op', 1, ''),"
        " (now() - toIntervalDay(3), 'p', 'public', 'a', 'other-org', 'op', 1, '')",
        f"INSERT INTO loom.agent_events_private ({columns}) VALUES"
        " (now() - toIntervalDay(4), 'o', 'public', 'a', 'grace', 'op', 1, '')",
    ]

    class _Local:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            return clickhouse_local.run(setup, sql, params)

    async def judge(org: str, labels: list[str]) -> list[bool]:
        return [sql_string(label) == served for label in labels]

    monkeypatch.setattr(audit_label, "served", judge)
    with request_work.bind(request_work.RequestWork()):
        seen = await repo.subjects_seen("o", ["public"], lookback_days=30, ch=_Local())
    assert set(seen) == {"bob", "carol", "grace"}
    now = datetime.now(UTC).replace(tzinfo=None)
    # bob's newest call in `public`: not the one in `hidden`, a worker's replay, a failed
    # call or a call whose labels the request is not served; eve's only call failed
    age = now - datetime.fromisoformat(str(seen["bob"]))  # clickhouse-local answers text
    assert timedelta(days=1, hours=23) < age < timedelta(days=2, hours=1)
    # Outside a request no label is served.
    seen = await repo.subjects_seen("o", ["public"], lookback_days=30, ch=_Local())
    assert set(seen) == {"bob", "grace"}
    assert await repo.subjects_seen("o", [], lookback_days=30, ch=_Local()) == {}
