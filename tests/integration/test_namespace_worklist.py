"""namespace.worklist over real rows: the conflicted rows, the rows whose verification
went stale and the proposed rows, by kind, ordered by the served reads of each row's key,
with each kind's whole count, and `kinds` choosing which kinds are listed. The items
under stewardship whose review needs a person are entries of the `review` kind, in the
order `stewardship.list` keeps.

Rows that need no embedding are inserted directly; a read whose rule is under test is a
real `memory.search`. Served rows are background inserts, so a test that reads one
polls for it.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.memory.domain import trust
from server.memory.domain.stewardship import MAX_ITEMS
from server.memory.store.sql import attested_sql
from server.settings.catalog import OP_BUDGETS_P99_MS
from tests.integration._eventually import overrides_adopted_sync, wait_until
from tests.integration._resources import unique_org
from tests.integration.test_stewardship import AGENT, _at_the_ceiling, _Team, _wording

NS = "worklist"
REVIEW = "review"
ANA = "ana@example.com"
BASE_AT = datetime(2026, 1, 1, tzinfo=UTC)
STALE = "stale_verification"
# Two content hashes, as the columns hold one: 64 hex digits.
SHA_A, SHA_B = "a" * 64, "b" * 64


class _Tenant:
    """One fresh org with the `worklist` namespace, an admin token and both clients."""

    def __init__(self, http: httpx.Client, ch: Any, mint: Callable[..., str]) -> None:
        self.http, self.ch, self._mint = http, ch, mint
        self.org = unique_org("worklist")
        self.token = self.mint()
        self._written = 0

    def mint(self, **claims: Any) -> str:
        """An admin token on the namespace; `claims` narrow it."""
        return self._mint(org=self.org, namespaces=[NS], roles=["admin"], **claims)

    def call(self, op: str, body: dict[str, Any] | None = None, token: str = "") -> Any:
        r = self.post(op, body, token)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    def post(self, op: str, body: dict[str, Any] | None = None, token: str = "") -> httpx.Response:
        return self.http.post(
            f"/v1/{op}",
            json={"org": self.org, "namespace": NS, **(body or {})},
            headers={"Authorization": f"Bearer {token or self.token}"},
        )

    def worklist(self, **body: Any) -> dict[str, Any]:
        return self.call("namespace.worklist", body)

    def row(
        self,
        key: str,
        status: str,
        *,
        session: str = "-",
        tombstoned: bool = False,
        version: int = 1,
        memory_id: str = "",
        **columns: Any,
    ) -> str:
        """A row of `loom.memory` written directly, each a second after the one before
        (the order inside a kind falls back to the oldest write). `columns` sets further
        columns by name; one left out takes its default, so the stored content hash is
        unset. Returns its id."""
        self._written += 1
        at = BASE_AT + timedelta(seconds=self._written)
        mid = memory_id or str(uuid.uuid4())
        self.ch.insert(
            "loom.memory",
            [
                [
                    self.org,
                    NS,
                    "bot",
                    "-",
                    session,
                    key,
                    "semantic",
                    f"stored value of {key}",
                    version,
                    at,
                    at,
                    mid,
                    status,
                    at if tombstoned else None,
                    *columns.values(),
                ]
            ],
            column_names=[
                "org",
                "namespace",
                "agent",
                "user_id",
                "session_id",
                "memory_key",
                "memory_type",
                "value",
                "version",
                "created_at",
                "updated_at",
                "memory_id",
                "status",
                "tombstoned_at",
                *columns,
            ],
        )
        return mid

    def served(self, memory_id: str, n: int, *, day: date | None = None, agent: str = "r") -> None:
        """Served rows written directly: `n` reads by `agent` on `day` (today)."""
        at = datetime.now(UTC).replace(microsecond=0)
        self.ch.insert(
            "loom.memory_served_daily",
            [[self.org, NS, memory_id, agent, day or at.date(), n, at]],
            column_names=["org", "namespace", "memory_id", "agent", "day", "served", "last_at"],
        )

    def stewarded(self, count: int) -> None:
        """`count` shared memories under stewardship, none reviewed: the memories in
        calls of 100, each value its own text, and the assignments in one insert."""
        keys = [f"glossary/term-{n:03d}" for n in range(count)]
        for start in range(0, count, 100):
            entries = [{"memory_key": k, "value": _wording()} for k in keys[start : start + 100]]
            self.call("memory.bulk_set", {"agent": "bot", "entries": entries})
        at = datetime.now(UTC).replace(tzinfo=None)
        self.ch.insert(
            "loom.stewardship_events",
            [
                [self.org, NS, "memory", key, "bot", at, "assign", ANA, 90, "process:lead"]
                for key in keys
            ],
            column_names=[
                "org",
                "namespace",
                "target_kind",
                "target_key",
                "agent",
                "at",
                "event",
                "steward",
                "review_every_days",
                "actor",
            ],
        )

    def remember(self, key: str, value: str, **extra: Any) -> dict[str, Any]:
        """A row written through the op, so a search can return it."""
        body = {"agent": "bot", "memory_key": key, "value": value, **extra}
        return self.call("memory.set", body)

    def search(self, query: str, **extra: Any) -> list[str]:
        """The keys one `memory.search` by the agent `bot` returned."""
        body = {"agent": "bot", "query": query, "top_k": 1, **extra}
        return [h["memory_key"] for h in self.call("memory.search", body)["results"]]

    def mark(self, key: str, status: str) -> None:
        """A newer version of the key's rows under `status`, as a decision writes one."""
        self.ch.command(
            "INSERT INTO loom.memory SELECT * REPLACE ({status:String} AS status, "
            "version + 1 AS version) FROM loom.memory FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
            parameters={"org": self.org, "ns": NS, "key": key, "status": status},
        )

    def served_total(self, memory_id: str = "") -> int:
        """The served reads the namespace recorded, or those on one row."""
        where = "org = {org:String} AND namespace = {ns:String}"
        params = {"org": self.org, "ns": NS}
        if memory_id:
            where += " AND memory_id = {mid:UUID}"
            params["mid"] = memory_id
        return int(
            self.ch.query(
                f"SELECT sum(served) FROM loom.memory_served_daily WHERE {where}",
                parameters=params,
            ).result_rows[0][0]
        )

    def read_until_served(self, key: str, query: str, memory_id: str, **extra: Any) -> None:
        """Search for `key` until the search returns it (its embedding lands in the
        background), then wait for that read's served row."""
        wait_until(
            lambda: self.search(query, **extra) == [key], description=f"a search returns {key}"
        )
        wait_until(
            lambda: self.served_total(memory_id) >= 1, description=f"the read of {key} is served"
        )


@pytest.fixture
def tenant(control_plane_url: str, ch_client: Any, mint_test_token: Callable[..., str]) -> Any:
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as http:
        yield _Tenant(http, ch_client, mint_test_token)


def _items(out: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [i for i in out["items"] if i["kind"] == kind]


def _kinds(out: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {k["kind"]: k for k in out["kinds"]}


def _totals(out: dict[str, Any]) -> dict[str, int]:
    """Each kind's whole count, by kind name."""
    return {k["kind"]: k["total"] for k in out["kinds"]}


def _verified(sha: str, by: str = "human:alice", at: datetime = BASE_AT) -> dict[str, Any]:
    """The attestation columns of a row `by` verified at `at`, over the content `sha`."""
    return {"verified_by": by, "verified_at": at, "verified_sha256": sha}


def _at(text: str | None) -> datetime | None:
    """A served timestamp as a naive UTC datetime to the second, which is what the
    `verified_at` column keeps; None stays None."""
    if text is None:
        return None
    return datetime.fromisoformat(text).replace(tzinfo=None, microsecond=0)


def test_the_most_served_conflict_is_listed_first(tenant: _Tenant) -> None:
    old = tenant.remember("deploy/window", "production deploys run on tuesday mornings only")
    new = tenant.remember("backup/schedule", "the orders database is backed up every night")
    tenant.read_until_served(
        "backup/schedule", "the orders database is backed up every night", new["memory_id"]
    )
    for key in ("deploy/window", "backup/schedule"):
        tenant.mark(key, "conflicted")
    out = tenant.worklist()
    first, second = _items(out, "conflict")
    # The older write would lead on the fallback order; the served key leads instead.
    assert (first["memory_key"], second["memory_key"]) == ("backup/schedule", "deploy/window")
    assert first["memory_id"] == new["memory_id"] and second["memory_id"] == old["memory_id"]
    assert first["served_count"] >= 1 and first["served_agents"] == 1
    assert first["last_served_at"] is not None
    assert (second["served_count"], second["served_agents"], second["last_served_at"]) == (
        0,
        0,
        None,
    )
    assert out["served_recorded"] is True
    assert (first["agent"], first["user_id"], first["session_id"]) == ("bot", "-", "-")
    assert "value" not in first and "stored value" not in str(out)


def test_a_key_lookup_and_a_dashboard_read_do_not_move_the_order(tenant: _Tenant) -> None:
    text = "the billing export is regenerated on the first of each month"
    # Written directly, so it is dated long before the row the op writes: `updated_at`
    # holds whole seconds, and two writes through the op can share one.
    tenant.row("deploy/window", "active")
    looked_at = tenant.remember("billing/export", text)
    sentinel = tenant.remember("oncall/rota", "the on-call rota changes hands on thursdays")
    wait_until(
        lambda: tenant.search(text, auto_touch=False) == ["billing/export"],
        description="the evaluation read returns the row",
    )
    # A key lookup, a dashboard read and an evaluation read: none is a served read.
    tenant.call("memory.get", {"agent": "bot", "memory_key": "billing/export"})
    assert tenant.search(text, consumer="loom-ui") == ["billing/export"]
    assert tenant.search(text, auto_touch=False) == ["billing/export"]
    # Served rows land after the answer: one counted read of another key is awaited, so
    # a row the reads above had written would have landed too.
    tenant.read_until_served(
        "oncall/rota", "the on-call rota changes hands on thursdays", sentinel["memory_id"]
    )
    for key in ("deploy/window", "billing/export"):
        tenant.mark(key, "conflicted")
    out = tenant.worklist()
    assert tenant.served_total(looked_at["memory_id"]) == 0
    assert [(i["memory_key"], i["served_count"]) for i in _items(out, "conflict")] == [
        ("deploy/window", 0),
        ("billing/export", 0),
    ]
    # No listed row was served, and the namespace did record a served read.
    assert out["served_recorded"] is True


def test_a_read_older_than_the_window_does_not_count(tenant: _Tenant) -> None:
    mid = tenant.row("deploy/window", "conflicted")
    today = datetime.now(UTC).date()
    # One row a day around the edge of a seven-day window, each a distinct power of two.
    by_day = {today - timedelta(days=back): 2**back for back in range(5, 10)}
    for day, n in by_day.items():
        tenant.served(mid, n, day=day)
    out = tenant.worklist(window_days=7)
    [item] = _items(out, "conflict")
    # The bound is taken from the answer, so the test holds across midnight.
    since = datetime.fromisoformat(out["computed_at"]).date() - timedelta(days=7)
    assert item["served_count"] == sum(n for day, n in by_day.items() if day > since)
    assert 0 < item["served_count"] < sum(by_day.values())
    assert out["window_days"] == 7


def test_copies_of_a_key_share_the_served_count(tenant: _Tenant) -> None:
    read = tenant.row("deploy/window", "conflicted", session="s1")
    tenant.row("deploy/window", "conflicted", session="s2")
    tenant.served(read, 3, agent="r1")
    tenant.served(read, 2, agent="r2")
    out = tenant.worklist()
    copies = _items(out, "conflict")
    assert sorted(i["session_id"] for i in copies) == ["s1", "s2"]
    assert [(i["served_count"], i["served_agents"]) for i in copies] == [(5, 2), (5, 2)]
    assert _kinds(out)["conflict"]["total"] == 2


def test_a_proposal_carries_the_reads_of_its_key(tenant: _Tenant) -> None:
    proposed = tenant.remember(
        "deploy/window", "production deploys run on wednesday mornings only", proposed=True
    )
    assert proposed["status"] == "proposed"
    # Another session states a fact under the same key; its reads are the key's.
    fact = tenant.remember(
        "deploy/window", "production deploys run on tuesday mornings only", session_id="s2"
    )
    assert fact["status"] == "active" and fact["memory_id"] != proposed["memory_id"]
    tenant.served(fact["memory_id"], 4)
    out = tenant.worklist()
    [item] = _items(out, "proposal")
    assert (item["memory_id"], item["session_id"]) == (proposed["memory_id"], "-")
    assert (item["served_count"], item["served_agents"]) == (4, 1)
    assert _items(out, "conflict") == []


def test_a_proposal_under_a_new_key_counts_zero(tenant: _Tenant) -> None:
    text = "the search cluster is resized before every quarterly load test"
    proposed = tenant.remember("search/resize", text, proposed=True)
    sentinel = tenant.remember("oncall/rota", "the on-call rota changes hands on thursdays")
    # A search for the proposal's own text, then a counted read of another key awaited:
    # a served row the first search had written would have landed too.
    assert tenant.search(text) != ["search/resize"]
    tenant.read_until_served(
        "oncall/rota", "the on-call rota changes hands on thursdays", sentinel["memory_id"]
    )
    out = tenant.worklist()
    [item] = _items(out, "proposal")
    assert item["memory_id"] == proposed["memory_id"]
    assert item["served_count"] == tenant.served_total(proposed["memory_id"]) == 0
    assert out["served_recorded"] is True
    assert "only when it asks for proposals" in _kinds(out)["proposal"]["reason"]


def test_a_read_that_asks_for_proposals_counts_on_the_proposal(tenant: _Tenant) -> None:
    text = "the search cluster is resized before every quarterly load test"
    proposed = tenant.remember("search/resize", text, proposed=True)
    tenant.read_until_served("search/resize", text, proposed["memory_id"], include_proposed=True)
    [item] = _items(tenant.worklist(), "proposal")
    assert item["served_count"] == tenant.served_total(proposed["memory_id"]) >= 1


def test_the_totals_add_up_to_the_review_badge(tenant: _Tenant) -> None:
    for i in range(3):
        tenant.row(f"conflict/{i}", "conflicted")
    for i in range(2):
        tenant.row(f"proposal/{i}", "proposed")
    for status in ("active", "rejected", "superseded", "duplicate"):
        tenant.row(f"other/{status}", status)
    tenant.row("conflict/gone", "conflicted", tombstoned=True)
    out = tenant.worklist()
    badge = tenant.call("conflicts.list", {"count_only": True, "fresh": True})
    kinds = _kinds(out)
    assert (kinds["conflict"]["total"], kinds["proposal"]["total"]) == (3, 2)
    assert (badge["total"], badge["proposals"]) == (3, 2)
    assert (kinds["conflict"]["settle_op"], kinds["conflict"]["settle_role"]) == (
        "conflicts.resolve",
        "admin",
    )
    assert (kinds["proposal"]["settle_op"], kinds["proposal"]["settle_role"]) == (
        "memory.proposal_decide",
        "admin",
    )


def test_limit_is_per_kind_and_total_is_exact(tenant: _Tenant) -> None:
    conflicts = [tenant.row(f"conflict/{i}", "conflicted") for i in range(3)]
    proposals = [tenant.row(f"proposal/{i}", "proposed") for i in range(2)]
    out = tenant.worklist(limit=2)
    kinds = _kinds(out)
    assert [k["kind"] for k in out["kinds"]] == ["conflict", STALE, REVIEW, "proposal"]
    assert (kinds["conflict"]["total"], kinds["conflict"]["truncated"]) == (3, True)
    assert (kinds["proposal"]["total"], kinds["proposal"]["truncated"]) == (2, False)
    # Two of each kind, the conflicts first; with no served read, the oldest write first.
    assert [(i["kind"], i["memory_id"]) for i in out["items"]] == [
        ("conflict", conflicts[0]),
        ("conflict", conflicts[1]),
        ("proposal", proposals[0]),
        ("proposal", proposals[1]),
    ]


def test_a_resolved_or_deleted_row_leaves_the_list(tenant: _Tenant) -> None:
    resolved = tenant.row("conflict/resolved", "conflicted")
    tenant.row("conflict/deleted", "conflicted")
    kept = tenant.row("conflict/kept", "conflicted")
    unwanted = tenant.remember(
        "proposal/rejected", "the staging cluster is rebuilt weekly", proposed=True
    )
    tenant.remember("proposal/deleted", "invoices are archived after ninety days", proposed=True)
    waiting = tenant.remember(
        "proposal/kept", "release notes are drafted on fridays", proposed=True
    )
    assert _totals(tenant.worklist()) == {"conflict": 3, "proposal": 3, STALE: 0, REVIEW: 0}

    # A settled conflict is a newer version under another status; a deleted one a tombstone.
    tenant.row("conflict/resolved", "active", version=2, memory_id=resolved)
    tenant.ch.command(
        "INSERT INTO loom.memory SELECT * REPLACE (now() AS tombstoned_at, version + 1 AS version) "
        "FROM loom.memory FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
        parameters={"org": tenant.org, "ns": NS, "key": "conflict/deleted"},
    )
    decided = tenant.call(
        "memory.proposal_decide",
        {
            "memory_keys": ["proposal/rejected"],
            "decision": "reject",
            "approved_sha256": {"proposal/rejected": unwanted["content_sha256"]},
            "reason": "not this team's",
        },
    )
    assert decided["decided"] == 1, decided
    tenant.call("memory.delete", {"agent": "bot", "memory_key": "proposal/deleted"})

    out = tenant.worklist()
    assert _totals(out) == {"conflict": 1, "proposal": 1, STALE: 0, REVIEW: 0}
    assert [(i["kind"], i["memory_id"]) for i in out["items"]] == [
        ("conflict", kept),
        ("proposal", waiting["memory_id"]),
    ]


def test_an_empty_namespace_answers_every_kind_with_zero(tenant: _Tenant) -> None:
    out = tenant.worklist()
    assert [(k["kind"], k["total"], k["truncated"]) for k in out["kinds"]] == [
        ("conflict", 0, False),
        (STALE, 0, False),
        (REVIEW, 0, False),
        ("proposal", 0, False),
    ]
    assert out["items"] == [] and out["served_recorded"] is False
    # Every reader lists every kind and no item is under stewardship: nothing is an
    # entry or withheld.
    assert (out["entries"], out["not_listed"], out["unknown_kinds"]) == ([], [], [])
    assert all((k["listing_role"], k["capped"]) == ("viewer", False) for k in out["kinds"])
    assert (out["org"], out["namespace"], out["window_days"]) == (tenant.org, NS, 30)
    assert all(k["reason"] and k["settle_op"] for k in out["kinds"])
    assert "key lookups" in out["served_covers"]


def test_served_recorded_is_false_when_the_namespace_served_nothing(tenant: _Tenant) -> None:
    tenant.row("deploy/window", "conflicted")
    old = tenant.row("backup/schedule", "active")
    # A read before the window is no read in it.
    tenant.served(old, 6, day=datetime.now(UTC).date() - timedelta(days=40))
    out = tenant.worklist(window_days=7)
    [item] = _items(out, "conflict")
    assert item["served_count"] == 0
    assert out["served_recorded"] is False


def test_used_and_harm_counts_are_the_rows_own(tenant: _Tenant) -> None:
    used = tenant.row("deploy/window", "conflicted", session="s1")
    tenant.row("deploy/window", "conflicted", session="s2")
    at = datetime.now(UTC).replace(microsecond=0)
    tenant.ch.insert(
        "loom.memory_usage_totals",
        [[used, tenant.org, NS, 0, 0, 3, 1, at, at], [used, tenant.org, NS, 0, 0, 2, 0, at, at]],
        column_names=[
            "memory_id",
            "org",
            "namespace",
            "evidence_count",
            "recall_count",
            "used_count",
            "harm_count",
            "last_recalled_at",
            "bumped_at",
        ],
    )
    by_session = {i["session_id"]: i for i in _items(tenant.worklist(), "conflict")}
    assert (by_session["s1"]["used_count"], by_session["s1"]["harm_count"]) == (5, 1)
    # The other copy of the key has totals of its own: none.
    assert (by_session["s2"]["used_count"], by_session["s2"]["harm_count"]) == (0, 0)


def test_a_verified_row_is_attested_or_stale_and_never_both(tenant: _Tenant) -> None:
    # Every pairing of an attested hash with a stored one. None leaves the stored column
    # out, so it holds its default.
    label = {None: "unset", "": "empty", "0": "0", SHA_A: "a", SHA_B: "b"}
    cases: dict[str, tuple[str, str | None]] = {}
    for attested in ("", "0", SHA_A, SHA_B):
        for stored in (None, "", "0", SHA_A, SHA_B):
            key = f"case/{label[attested]}/{label[stored]}"
            content = {} if stored is None else {"content_sha256": stored}
            tenant.row(key, "active", **_verified(attested), **content)
            cases[key] = (attested, stored)
    tenant.row("case/never-verified", "active", content_sha256=SHA_A)
    rows = tenant.ch.query(
        f"SELECT memory_key, toUInt8({trust.STALE_SQL}), toUInt8({attested_sql()}) "
        "FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": tenant.org, "ns": NS},
    ).result_rows
    found = {key: (bool(stale), bool(bound)) for key, stale, bound in rows}
    assert found.pop("case/never-verified") == (False, False)
    assert found.keys() == cases.keys()
    for key, (attested, stored) in cases.items():
        stale, bound = found[key]
        assert stale != bound, key
        # The state a read derives from the same two hashes.
        state = trust.verification_state("human:alice", attested, "0" if stored is None else stored)
        assert stale == (state == "stale"), key
    # Two pairings bind: the same set hash on both sides.
    assert sorted(key for key, (_, bound) in found.items() if bound) == ["case/a/a", "case/b/b"]
    out = tenant.worklist(limit=100)
    assert {i["memory_key"] for i in _items(out, STALE)} == {
        key for key, (stale, _) in found.items() if stale
    }
    assert _kinds(out)[STALE]["total"] == len(cases) - 2


def test_an_edited_verified_row_is_listed_and_leaves_when_verified_again(tenant: _Tenant) -> None:
    key = {"agent": "bot", "memory_key": "deploy/window"}
    written = tenant.remember("deploy/window", "production deploys run on tuesday mornings only")
    verified = tenant.call("memory.verify", key)
    assert verified["changed"] and verified["verified_by"]
    # A verification that binds the content waits for nobody.
    out = tenant.worklist()
    assert _kinds(out)[STALE]["total"] == 0 and out["items"] == []

    def edit(value: str) -> None:
        edited = tenant.call(
            "memory.update_by_id", {"memory_id": written["memory_id"], "value": value}
        )
        assert edited["updated"], edited

    edit("production deploys run on wednesday mornings only")
    out = tenant.worklist()
    [item] = out["items"]
    assert (item["kind"], item["memory_id"]) == (STALE, written["memory_id"])
    assert (item["memory_key"], item["agent"]) == ("deploy/window", "bot")
    assert item["verified_by"] == verified["verified_by"]
    assert _at(item["verified_at"]) == _at(verified["verified_at"])
    kind = _kinds(out)[STALE]
    assert (kind["total"], kind["truncated"]) == (1, False)
    assert (kind["settle_op"], kind["settle_role"]) == ("memory.verify", "writer")
    assert "verification" in kind["reason"]

    # Verifying again binds the content as it is.
    assert tenant.call("memory.verify", key)["changed"]
    out = tenant.worklist()
    assert _kinds(out)[STALE]["total"] == 0 and out["items"] == []

    # A second edit lists it again; a revoke withdraws the verification.
    edit("production deploys run on thursday mornings only")
    assert [i["kind"] for i in tenant.worklist()["items"]] == [STALE]
    revoked = tenant.call("memory.verify", {**key, "revoke": True})
    assert revoked["changed"] and revoked["verified_by"] == ""
    out = tenant.worklist()
    assert _kinds(out)[STALE]["total"] == 0 and out["items"] == []


def test_a_conflicted_stale_row_is_listed_under_both_kinds(tenant: _Tenant) -> None:
    stale = {**_verified(SHA_A), "content_sha256": SHA_B}
    both = tenant.row("deploy/window", "conflicted", **stale)
    # The same stale attestation on a proposal, on a deleted row and on a row that is
    # neither active nor conflicted: none is a stale verification.
    proposed = tenant.row("search/resize", "proposed", **stale)
    tenant.row("backup/schedule", "active", tombstoned=True, **stale)
    for status in ("rejected", "superseded", "duplicate"):
        tenant.row(f"other/{status}", status, **stale)
    out = tenant.worklist()
    assert [(i["kind"], i["memory_id"]) for i in out["items"]] == [
        ("conflict", both),
        (STALE, both),
        ("proposal", proposed),
    ]
    assert [(k["kind"], k["total"]) for k in out["kinds"]] == [
        ("conflict", 1),
        (STALE, 1),
        (REVIEW, 0),
        ("proposal", 1),
    ]


def test_a_row_with_an_unset_stored_hash_is_listed(tenant: _Tenant) -> None:
    # Written with no content hash: the column holds its default, which binds nothing.
    mid = tenant.row("deploy/window", "active", **_verified(SHA_A))
    # A row whose stored hash is the attested one, beside it, is listed by neither read.
    tenant.row("backup/schedule", "active", content_sha256=SHA_A, **_verified(SHA_A))
    [item] = tenant.worklist()["items"]
    assert (item["kind"], item["memory_id"]) == (STALE, mid)
    report = tenant.call("namespace.validate")
    finding = next(f for f in report["findings"] if f["check"] == STALE)
    assert finding["count"] == 1
    assert [s["memory_key"] for s in finding["samples"]] == ["deploy/window"]


def test_items_carry_who_verified_and_when(tenant: _Tenant) -> None:
    at = BASE_AT + timedelta(days=3)
    tenant.row("conflict/unverified", "conflicted")
    # Its verification binds its content: a conflict, and no stale verification.
    tenant.row("conflict/verified", "conflicted", content_sha256=SHA_A, **_verified(SHA_A, at=at))
    tenant.row("proposal/verified", "proposed", content_sha256=SHA_B, **_verified(SHA_A, at=at))
    tenant.row("fact/edited", "active", content_sha256=SHA_B, **_verified(SHA_A, "process:ci", at))
    out = tenant.worklist()
    when = at.replace(tzinfo=None)
    assert [
        (i["kind"], i["memory_key"], i["verified_by"], _at(i["verified_at"])) for i in out["items"]
    ] == [
        ("conflict", "conflict/unverified", "", None),
        ("conflict", "conflict/verified", "human:alice", when),
        (STALE, "fact/edited", "process:ci", when),
        ("proposal", "proposal/verified", "human:alice", when),
    ]


def test_a_narrowed_token_is_refused(tenant: _Tenant) -> None:
    tenant.row("deploy/window", "conflicted")
    r = tenant.post("namespace.worklist", token=tenant.mint(read_user_id="u1"))
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert "deploy/window" not in r.text
    for bad in ({"window_days": 0}, {"window_days": 91}, {"limit": 0}, {"limit": 101}):
        assert tenant.post("namespace.worklist", bad).status_code == 422, bad


def test_the_call_writes_nothing(tenant: _Tenant) -> None:
    tenant.row("deploy/window", "conflicted")
    tenant.row("search/resize", "proposed")
    sentinel = tenant.remember("oncall/rota", "the on-call rota changes hands on thursdays")
    out = tenant.worklist()
    assert _totals(out) == {"conflict": 1, "proposal": 1, STALE: 0, REVIEW: 0}
    # Background rows land after the answer: a counted read of the sentinel is awaited, so
    # a row the worklist call had written would have landed too.
    tenant.read_until_served(
        "oncall/rota", "the on-call rota changes hands on thursdays", sentinel["memory_id"]
    )
    scope = {"org": tenant.org, "ns": NS}
    where = "WHERE org = {org:String} AND namespace = {ns:String}"

    def rows(sql: str) -> list[tuple[Any, ...]]:
        return list(tenant.ch.query(f"{sql} {where}", parameters=scope).result_rows)

    served = rows("SELECT DISTINCT toString(memory_id) FROM loom.memory_served_daily")
    assert served == [(sentinel["memory_id"],)]
    receipts = rows("SELECT DISTINCT operation, item_key FROM loom.read_receipts")
    assert all(r == ("memory.search", "oncall/rota") for r in receipts), receipts
    for table in ("loom.memory_usage_events", "loom.memory_usage_totals"):
        used = rows(f"SELECT DISTINCT toString(memory_id) FROM {table}")
        assert all(r == (sentinel["memory_id"],) for r in used), (table, used)
    audited = rows("SELECT DISTINCT event_type FROM loom.audit_log")
    assert not [r for r in audited if "worklist" in str(r[0])], audited


def test_kinds_empty_answers_totals_and_no_item(tenant: _Tenant) -> None:
    conflicts = [tenant.row(f"conflict/{i}", "conflicted") for i in range(3)]
    proposals = [tenant.row(f"proposal/{i}", "proposed") for i in range(2)]
    whole = {"conflict": 3, "proposal": 2, STALE: 0, REVIEW: 0}
    # An empty list counts every kind and lists none.
    out = tenant.worklist(kinds=[], limit=2)
    assert _totals(out) == whole
    assert (out["items"], out["entries"], out["unknown_kinds"]) == ([], [], [])
    assert _kinds(out)["conflict"]["truncated"] is True
    # A named kind is listed under the limit; the others are counted.
    out = tenant.worklist(kinds=["proposal"], limit=1)
    assert _totals(out) == whole
    assert [(i["kind"], i["memory_id"]) for i in out["items"]] == [("proposal", proposals[0])]
    # A name the server does not know is skipped and returned, once.
    out = tenant.worklist(kinds=["later_kind", "conflict", "later_kind"])
    assert out["unknown_kinds"] == ["later_kind"]
    assert [i["memory_id"] for i in out["items"]] == conflicts
    assert _totals(out) == whole
    # Omitted, every kind is listed.
    assert len(tenant.worklist()["items"]) == 5
    for bad in ({"kinds": ["k"] * 21}, {"kinds": ["k" * 65]}, {"kinds": "conflict"}):
        assert tenant.post("namespace.worklist", bad).status_code == 422, bad


def test_forty_parallel_reads_during_writes_stay_inside_the_budget(tenant: _Tenant) -> None:
    seeded, readers, stewarded = 200, 40, MAX_ITEMS
    statuses = ("conflicted", "proposed")
    writing = threading.Event()
    # A namespace at the stewardship ceiling: every read derives each item's state.
    tenant.stewarded(stewarded)

    def write() -> None:
        for n in range(seeded):
            tenant.row(f"stress/{n}", statuses[n % 2])
            writing.set()

    def read() -> tuple[httpx.Response, float]:
        started = time.perf_counter()
        r = tenant.post("namespace.worklist", {"limit": 100})
        return r, (time.perf_counter() - started) * 1000

    with ThreadPoolExecutor(max_workers=readers + 1) as pool:
        writer = pool.submit(write)
        # The reads start once the first row landed, all at once, while the rest land.
        assert writing.wait(timeout=60)
        answers = [f.result() for f in [pool.submit(read) for _ in range(readers)]]
        writer.result()
    assert [r.status_code for r, _ in answers] == [200] * readers
    per_kind = seeded // len(statuses)
    for r, _ in answers:
        totals = _totals(r.json())
        # A read during the writes counts the rows that landed, never more than were written.
        assert 0 <= totals["conflict"] <= per_kind and 0 <= totals["proposal"] <= per_kind
        assert totals[STALE] == 0
        assert len(r.json()["items"]) <= 2 * 100
    timings = sorted(ms for _, ms in answers)
    p99 = timings[min(len(timings) - 1, round(0.99 * len(timings)))]
    assert p99 <= OP_BUDGETS_P99_MS["namespace.worklist"], timings
    # Once the writes are done the count is exact.
    out = tenant.worklist(limit=100)
    assert _totals(out) == {
        "conflict": per_kind,
        "proposal": per_kind,
        STALE: 0,
        REVIEW: stewarded,
    }
    assert len(out["items"]) == seeded


def _since(text: str) -> datetime:
    """A served time as aware UTC: the worklist serves naive UTC, stewardship aware."""
    at = datetime.fromisoformat(text)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _reviewed_ago(ch: Any, team: _Team, key: str, sha: str, days: int) -> None:
    """A confirmed review of the content `sha`, recorded `days` ago."""
    ch.insert(
        "loom.stewardship_events",
        [
            [
                team.org,
                team.ns,
                "memory",
                key,
                AGENT,
                datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days),
                "review",
                "confirmed",
                sha,
                f"human:{ANA}",
            ]
        ],
        column_names=[
            "org",
            "namespace",
            "target_kind",
            "target_key",
            "agent",
            "at",
            "event",
            "result",
            "sha256",
            "actor",
        ],
    )


def _reviews(team: _Team, token: str | None = None, **body: Any) -> dict[str, Any]:
    return team.call("namespace.worklist", token, kinds=[REVIEW], **body)


def test_a_late_review_is_listed_and_leaves_when_reviewed(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Fails when an item whose confirmed review ran out is not an entry, when the entry
    carries anything but the item's address, state and time, or when it stays listed
    after a person confirmed the content again."""
    team = _Team(control_plane_url, mint_test_token, "worklist-review")
    late, never = "glossary/sla", "glossary/slo"
    for key in (late, never):
        team.remember(key)
    team.grant(ANA)
    for key in (late, never):
        team.assign(key, steward=ANA, review_every_days=90)
    sha = team.read(late)["content_sha256"]
    _reviewed_ago(ch_client, team, late, sha, 190)

    # Every viewer of the namespace reads the kind.
    viewer = mint_test_token(org=team.org, namespaces=[team.ns], roles=["viewer"], subject="reader")
    out = _reviews(team, viewer)
    kind = _kinds(out)[REVIEW]
    assert (kind["total"], kind["truncated"], kind["capped"]) == (2, False, False)
    assert (kind["settle_op"], kind["settle_role"], kind["listing_role"]) == (
        "stewardship.review",
        "writer",
        "viewer",
    )
    assert (out["items"], out["not_listed"]) == ([], [])
    # The list's order: by state, so the item with no review comes before the late one.
    first, second = out["entries"]
    assert (first["target_key"], first["state"]) == (never, "never_reviewed")
    item = team.item(late)
    waiting_since = second.pop("waiting_since")
    assert second == {
        "kind": REVIEW,
        "target_kind": "memory",
        "target_key": late,
        "agent": AGENT,
        "ref": "",
        "revision": None,
        "state": "overdue",
        "label": late,
    }
    # It waits since its confirmed review ran out, 100 days ago; the other since its
    # assignment.
    assert _since(waiting_since) == _since(item["next_review_at"])
    assert _since(waiting_since) < datetime.now(UTC) - timedelta(days=99)
    assert _since(first["waiting_since"]) == _since(team.item(never)["assigned_at"])
    # No entry carries the value or its hash.
    assert sha not in str(out) and "is defined by note" not in str(out)

    assert team.review(team.person(ANA), late, sha).status_code == 200
    out = _reviews(team)
    assert [(e["target_key"], e["state"]) for e in out["entries"]] == [(never, "never_reviewed")]
    assert _kinds(out)[REVIEW]["total"] == 1


def test_more_reviews_than_the_limit_are_truncated_in_the_lists_order(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when the entries under the limit are not the head of `stewardship.list`,
    or when the count is the listed entries and not every waiting item."""
    team = _Team(control_plane_url, mint_test_token, "worklist-cut")
    keys = [f"glossary/term-{n}" for n in range(6)]
    for key in keys:
        team.remember(key)
    team.grant(ANA)
    for key in keys:
        team.assign(key, steward=ANA, review_every_days=90)
    # An item with no steward has a problem, which leads the list whatever its key.
    team.assign(keys[4], steward="")
    listed = team.call("stewardship.list", limit=3)
    head = [(i["target_key"], i["agent"]) for i in listed["items"]]
    assert head[0] == (keys[4], AGENT) and listed["truncated"] is True

    out = _reviews(team, limit=3)
    assert [(e["target_key"], e["agent"]) for e in out["entries"]] == head
    kind = _kinds(out)[REVIEW]
    assert (kind["total"], kind["truncated"]) == (len(keys), True)
    # Under a limit that holds them all the kind is whole.
    whole = _reviews(team, limit=len(keys))
    assert len(whole["entries"]) == len(keys) and _kinds(whole)[REVIEW]["truncated"] is False


def test_parallel_reads_during_reviews_never_fail(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """Forty reads at once while a person confirms 200 items one after another. Fails on
    a read that is not answered 200, on an answer where the kind is neither counted nor
    named as unavailable with the retryable code of a head that moved, or on a count
    above what was seeded."""
    seeded, readers = 200, 40
    team = _Team(control_plane_url, mint_test_token, "worklist-reviews")
    # The reads and the reviews share the namespace's `default` bucket, and the seed's
    # writes its `memory` one: the operator's override raises both on this namespace.
    platform = mint_test_token(org="*", roles=["platform_admin"], subject="worklist-operator")
    for op_class in ("default", "memory"):
        raised = httpx.post(
            f"{control_plane_url}/v1/admin/ratelimit.set",
            json={"namespace": team.ns, "op_class": op_class, "capacity": 2000, "rate": 200},
            headers={"Authorization": f"Bearer {platform}"},
            timeout=30.0,
        )
        assert raised.status_code == 200, raised.text
    overrides_adopted_sync()
    keys = [f"glossary/term-{n:03d}" for n in range(seeded)]
    _at_the_ceiling(team, ch_client, keys)
    listed = team.call("memory.list", agent=AGENT, limit=seeded)
    hashes = {m["memory_key"]: m["content_sha256"] for m in listed["entries"]}
    assert len(hashes) == seeded and all(hashes.values())
    ana = team.person(ANA)
    reviewing = threading.Event()

    def review() -> list[int]:
        answered = []
        for key in keys:
            answered.append(team.review(ana, key, hashes[key]).status_code)
            reviewing.set()
        return answered

    def read() -> httpx.Response:
        return team.refused("namespace.worklist", kinds=[REVIEW], limit=100)

    with ThreadPoolExecutor(max_workers=readers + 1) as pool:
        reviewer = pool.submit(review)
        # The reads start once the first review landed, all at once, while the rest land.
        assert reviewing.wait(timeout=120)
        answers = [f.result() for f in [pool.submit(read) for _ in range(readers)]]
        reviewed = reviewer.result()
    assert [r.status_code for r in answers] == [200] * readers
    for r in answers:
        out = r.json()
        if REVIEW in _kinds(out):
            # A read during the reviews counts the items still waiting, never more than
            # were put under stewardship.
            assert 0 <= _kinds(out)[REVIEW]["total"] <= seeded
            assert len(out["entries"]) <= 100
        else:
            # A confirm writes the memory's attestation: a read that found the head
            # moving says so and counts nothing.
            assert [(n["kind"], n["cause"], n["code"]) for n in out["not_listed"]] == [
                (REVIEW, "unavailable", "OVERLOADED")
            ]
            assert out["entries"] == []
    assert reviewed == [200] * seeded
    # Once every item is confirmed, the kind is listed and holds nothing.
    out = _reviews(team)
    assert (_kinds(out)[REVIEW]["total"], out["entries"], out["not_listed"]) == (0, [], [])
