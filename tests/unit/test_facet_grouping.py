"""A namespace's person grouping: the column the migration adds, when a change is admitted,
and the refusal of a count over a person facet where a namespace read denies it.

These fail when the migration is not additive or defaults to anything but `allow`, the
gate names another migration, a change is stored before every replica runs the
migration, a call that changes nothing reads the fleet, an unread policy serves the
grouping, a stored value other than `allow` reads as allowed, a refusal writes no audit
row for a denying namespace or writes a person value in one, a filter by one person or a
count over another field reads the policy, a request with an unknown filter is refused
for person grouping, or a count over a person field is served where a namespace denies
it, one whose class is hidden from the caller counted under `masked` included."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import machines
from server.core.errors import AuthInsufficientError, OverloadedError, ValidationError
from server.core.field_classes import Declaration
from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR
from server.identity.app import facet_grouping
from server.identity.domain.facet_grouping import FACET_GROUPING_MIGRATION, denies, served
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.app import coverage_sources, facet_reads
from server.knowledge.domain.facet_counts import DeclaredField
from server.knowledge.store import source_rules
from server.observability import audit
from server.observability.budget_shape import budget_shape_var
from tests.unit._field_class_world import classed_world

KNOWN = {
    "assignee": DeclaredField(frozenset({"person"})),
    "component": DeclaredField(frozenset({"keyword"})),
    "reviewer": DeclaredField(frozenset({"keyword", "person"})),
}
MIGRATION_FILE = f"{FACET_GROUPING_MIGRATION:03d}_namespace_facet_person_grouping.sql"


def test_the_gate_names_the_migration_that_adds_the_column() -> None:
    assert [p.name for p in MIGRATIONS_DIR.glob(f"{FACET_GROUPING_MIGRATION:03d}_*.sql")] == [
        MIGRATION_FILE
    ]
    text = " ".join((MIGRATIONS_DIR / MIGRATION_FILE).read_text().split())
    assert (
        "ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS `facet_person_grouping` "
        "LowCardinality(String) DEFAULT 'allow';" in text
    )
    (head,) = PG_MIGRATIONS_DIR.glob("*_namespace_facet_person_grouping.sql")
    assert (
        "ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS facet_person_grouping text "
        "NOT NULL DEFAULT 'allow';" in " ".join(head.read_text().split())
    )


@pytest.mark.parametrize(
    ("stored", "denied"), [("allow", False), ("deny", True), ("", True), ("other", True)]
)
def test_only_allow_reads_as_allowed(stored: str, denied: bool) -> None:
    assert denies(stored) is denied
    assert served(stored) == ("deny" if denied else "allow")


def test_a_row_reads_as_served_and_no_row_or_no_column_reads_allow() -> None:
    assert facet_grouping.policy_of(None) == "allow"
    assert facet_grouping.policy_of({"namespace": "eng"}) == "allow"
    assert facet_grouping.policy_of({"facet_person_grouping": "deny"}) == "deny"
    assert facet_grouping.policy_of({"facet_person_grouping": "other"}) == "deny"


async def test_a_change_waits_for_every_replica_and_a_kept_value_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []
    at = {"value": False}

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return at["value"]

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    held = {"facet_person_grouping": "deny"}
    assert await facet_grouping.admit(None, held, ch=None) is False
    assert await facet_grouping.admit("deny", held, ch=None) is False
    assert await facet_grouping.admit("allow", None, ch=None) is False
    assert asked == []

    with pytest.raises(OverloadedError) as refused:
        await facet_grouping.admit("deny", None, ch=None)
    assert refused.value.status_code == 503
    assert refused.value.message == machines.ROLLOUT_INCOMPLETE
    assert refused.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert asked == [FACET_GROUPING_MIGRATION]

    at["value"] = True
    token = budget_shape_var.set("")
    try:
        assert await facet_grouping.admit("allow", held, ch=None) is True
        assert budget_shape_var.get() == "person_grouping"
    finally:
        budget_shape_var.reset(token)


async def test_the_denying_namespaces_are_read_and_an_unread_policy_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def rows(org: str, namespaces: Any, **_: Any) -> dict[str, str]:
        return {"eng": "deny", "ops": "allow", "docs": "deny"}

    monkeypatch.setattr(namespaces_repo, "person_grouping", rows)
    assert await facet_grouping.denied_in("acme", ["eng", "ops", "docs", "new"]) == (
        "docs",
        "eng",
    )

    async def down(org: str, namespaces: Any, **_: Any) -> dict[str, str]:
        raise TimeoutError("read timed out")

    monkeypatch.setattr(namespaces_repo, "person_grouping", down)
    with pytest.raises(OverloadedError) as unread:
        await facet_grouping.denied_in("acme", ["eng"])
    assert unread.value.status_code == 503
    assert unread.value.extra == {"retry_after_s": 1}
    assert unread.value.message == facet_grouping.POLICY_UNREAD


class Policy:
    """The namespaces that deny person grouping, the reads of them and the audit rows."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, denied: tuple[str, ...]) -> None:
        self.denied = denied
        self.reads: list[list[str]] = []
        self.rows: list[tuple[str, dict[str, Any]]] = []

        async def denied_in(org: str, namespaces: Any) -> tuple[str, ...]:
            self.reads.append(list(namespaces))
            return self.denied

        async def emit(event_type: str, **kw: Any) -> str:
            self.rows.append((event_type, kw))
            return ""

        monkeypatch.setattr(facet_grouping, "denied_in", denied_in)
        monkeypatch.setattr(audit, "emit", emit)
        monkeypatch.setattr(facet_reads, "writer_actor", lambda: "user:ana@example.com")
        monkeypatch.setattr(facet_reads, "current_operation", lambda: "knowledge.search")


async def test_a_count_over_a_person_field_is_refused_with_a_row_per_denying_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = Policy(monkeypatch, ("eng", "ops"))
    with pytest.raises(ValidationError) as refused:
        await facet_reads.refuse_person_grouping(
            "acme", ["eng", "ops", "docs"], ["component", "reviewer", "assignee"], KNOWN
        )
    assert refused.value.status_code == 422
    assert refused.value.extra == {
        "reason": "person_grouping_denied",
        "fields": ["assignee", "reviewer"],
        "denied_in": ["eng", "ops"],
    }
    assert refused.value.message.startswith(
        "grouping by the person facet 'assignee' is denied in 'eng', 'ops'"
    )
    assert policy.reads == [["eng", "ops", "docs"]]
    subject = {"op": "knowledge.search", "fields": ["assignee", "reviewer"]}
    assert sorted((kw["namespace"], kw["actor"], kw["subject"]) for _, kw in policy.rows) == [
        ("eng", "user:ana@example.com", subject),
        ("ops", "user:ana@example.com", subject),
    ]
    assert {event for event, _ in policy.rows} == {"knowledge.person_grouping_refused"}
    assert all(kw["org"] == "acme" for _, kw in policy.rows)


async def test_no_person_field_or_no_denying_namespace_is_no_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = Policy(monkeypatch, ("eng",))
    await facet_reads.refuse_person_grouping("acme", ["eng"], ["component"], KNOWN)
    assert policy.reads == []
    policy.denied = ()
    await facet_reads.refuse_person_grouping("acme", ["eng"], ["assignee"], KNOWN)
    assert (policy.reads, policy.rows) == ([["eng"]], [])


async def test_a_search_filters_by_one_person_and_refuses_counting_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def live(org: str, namespaces: Any, *, kinds: Any = ()) -> dict[tuple[str, str], str]:
        # No source here is of a kind that ships default facets.
        return {} if kinds else {("eng", "tickets"): "sid-1"}

    async def declared(org: str, sources: Any, **_: Any) -> tuple[dict[str, DeclaredField], bool]:
        return dict(KNOWN), False

    monkeypatch.setattr(coverage_sources, "live_sources", live)
    monkeypatch.setattr(source_rules, "declared_facets", declared)
    policy = Policy(monkeypatch, ("eng",))
    ask = await facet_reads.resolve("acme", ["eng"], {"assignee": "u-7f3a"}, ["component"], None)
    assert [p.field for p in ask.filters] == ["assignee"]
    assert ask.count_fields == ("component",)
    assert policy.reads == []

    with pytest.raises(ValidationError) as refused:
        await facet_reads.resolve("acme", ["eng"], {"assignee": "u-7f3a"}, ["assignee"], None)
    assert refused.value.extra["reason"] == "person_grouping_denied"
    assert policy.reads == [["eng"]]
    ((_, row),) = policy.rows
    assert "u-7f3a" not in str(row["subject"])

    # A filter on an undeclared field is refused first: no policy read, no audit row.
    with pytest.raises(ValidationError) as unknown:
        await facet_reads.resolve("acme", ["eng"], {"team": "core"}, ["assignee"], None)
    assert unknown.value.extra["reason"] == "unknown_facet"
    assert (len(policy.reads), len(policy.rows)) == (1, 1)


async def test_a_count_over_a_hidden_person_field_is_refused_where_grouping_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The denial applies before field-class masking: a count over a person field whose
    class is hidden from the caller is refused as any count of people there is, never
    counted under `masked`. A filter that compares a hidden field's values is refused
    first, 403, as a request refused otherwise leaves no person grouping audit row."""

    async def live(org: str, namespaces: Any, *, kinds: Any = ()) -> dict[tuple[str, str], str]:
        return {} if kinds else {("eng", "tickets"): "sid-1"}

    async def declared(org: str, sources: Any, **_: Any) -> tuple[dict[str, DeclaredField], bool]:
        return dict(KNOWN), False

    monkeypatch.setattr(coverage_sources, "live_sources", live)
    monkeypatch.setattr(source_rules, "declared_facets", declared)
    classed_world(
        monkeypatch,
        [
            Declaration("eng", "assignee", "contact", "facet:tickets/assignee"),
            Declaration("eng", "component", "customer_id", "facet:tickets/component"),
        ],
    )
    policy = Policy(monkeypatch, ("eng",))
    with pytest.raises(ValidationError) as refused:
        await facet_reads.resolve("acme", ["eng"], None, ["assignee"], None)
    assert refused.value.extra["reason"] == "person_grouping_denied"
    assert (len(policy.reads), len(policy.rows)) == (1, 1)

    with pytest.raises(AuthInsufficientError) as hidden:
        await facet_reads.resolve("acme", ["eng"], {"component": "ACME-7"}, ["assignee"], None)
    assert hidden.value.extra == {"reason": "field_class_not_granted", "field": "component"}
    assert (len(policy.reads), len(policy.rows)) == (1, 1)


async def test_register_stores_a_change_on_a_ready_fleet_committed_and_audited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.api.models import NamespaceRegisterInput
    from server.identity.app import namespace as register
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
    from tests.unit.test_namespace_register_preserve import _CH, _existing

    class Registry(_CH):
        async def insert(
            self, table: str, rows: list[dict[str, Any]], settings: Any = None
        ) -> None:
            await super().insert(table, rows)
            self.settings.append(settings)

    held = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], facet_person_grouping="allow")
    ch = Registry(held)
    ch.settings = []
    ready = {"value": False}
    rows: list[tuple[str, Any]] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration != FACET_GROUPING_MIGRATION or ready["value"]

    async def emit(event_type: str, **kw: Any) -> str:
        rows.append((event_type, kw["subject"]))
        return ""

    monkeypatch.setattr(register, "get_client", lambda: ch)
    monkeypatch.setattr(register, "resolve_subject", lambda *_a, **_k: "o@x")
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(audit, "emit", emit)
    ask = NamespaceRegisterInput(
        org="o",
        namespace="n",
        owner_email="o@x",
        tags=[AUTO_REGISTER_TAG],
        facet_person_grouping="deny",
    )
    with pytest.raises(OverloadedError) as refused:
        await register.handle_namespace_register(ask)
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert ch.inserts == []

    ready["value"] = True
    await register.handle_namespace_register(ask)
    (table, (row,)) = ch.inserts[0]
    assert (table, row["facet_person_grouping"]) == ("loom.namespaces", "deny")
    assert ch.settings[0] == {"async_insert": 0, "wait_for_async_insert": 1}
    grouped = [subject for event, subject in rows if event == "namespace.facet_person_grouping"]
    assert grouped == [{"from": "allow", "to": "deny"}]
