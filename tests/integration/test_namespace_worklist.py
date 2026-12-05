"""namespace.worklist over real rows: the conflicted and proposed rows of a namespace by
kind, ordered by the served reads of each row's key, with each kind's whole count.

Rows that need no embedding are inserted directly; a read whose rule is under test is a
real `memory.search`. Served rows are background inserts, so a test that reads one
polls for it.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

NS = "worklist"
BASE_AT = datetime(2026, 1, 1, tzinfo=UTC)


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
    ) -> str:
        """A row of `loom.memory` written directly, each a second after the one before
        (the order inside a kind falls back to the oldest write). Returns its id."""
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
    assert [k["kind"] for k in out["kinds"]] == ["conflict", "proposal"]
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
    assert [k["total"] for k in tenant.worklist()["kinds"]] == [3, 3]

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
    assert [k["total"] for k in out["kinds"]] == [1, 1]
    assert [(i["kind"], i["memory_id"]) for i in out["items"]] == [
        ("conflict", kept),
        ("proposal", waiting["memory_id"]),
    ]


def test_an_empty_namespace_answers_every_kind_with_zero(tenant: _Tenant) -> None:
    out = tenant.worklist()
    assert [(k["kind"], k["total"], k["truncated"]) for k in out["kinds"]] == [
        ("conflict", 0, False),
        ("proposal", 0, False),
    ]
    assert out["items"] == [] and out["served_recorded"] is False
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
    assert [k["total"] for k in out["kinds"]] == [1, 1]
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
