"""The governance inventory (`server/core/governance_fields.py`): every column of every
governance table is classified, and each change of a governed field has the effect its
rule names."""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import uuid
from collections.abc import Collection, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args

import pytest

from server.auth import bot_flags, consent
from server.code.app import repo_admin
from server.code.domain import inheritance
from server.core import governance_fields as gf
from server.core import pg_grants
from server.core.environment_tier import TIERS
from server.core.governance_fields import classify
from server.identity.api.models import VisibilityStr
from server.identity.app import namespace_classification
from server.identity.domain import join_policy
from server.identity.domain.grants import GrantStatus
from server.identity.domain.invites import Invite
from server.knowledge.domain import exposure
from server.knowledge.domain.legal_holds import HOLD_STATES
from server.knowledge.domain.source_rules import RULE_KINDS
from server.knowledge.domain.sources import EVIDENCE_MODES, MIRRORED_ACCESS, NAMESPACE_ACCESS
from server.operations.base import GRANT_ROLES
from server.settings import Settings
from tests.unit.schema_ddl import pg_column_lines

SCHEMAS = Path(__file__).resolve().parents[2] / "schemas"
SCHEMA = (SCHEMAS / "schema.sql").read_text()

NOW = datetime(2026, 1, 1)


def _column_lines(table: str) -> list[tuple[str, str]]:
    """Each column of `table` in schemas/schema.sql, with the rest of its line."""
    m = re.search(
        rf"CREATE TABLE IF NOT EXISTS {re.escape(table)}\n\((.*?)\n\)\nENGINE", SCHEMA, re.S
    )
    assert m, f"{table} is not in schemas/schema.sql"
    return re.findall(r"(?m)^\s{4}`(\w+)`(.*)$", m.group(1))


def _columns(table: str) -> set[str]:
    return {
        name
        for name, rest in _column_lines(table)
        if " MATERIALIZED " not in rest and " ALIAS " not in rest
    }


@pytest.mark.parametrize("table", sorted(gf.GOVERNANCE_TABLES))
def test_every_column_is_governed_or_ordinary(table: str) -> None:
    """A column added to a governance table fails here until it is classified: governed by
    its effect, or ordinary with the reason no access or retention reads it."""
    named = {f for t, f in gf.GOVERNED_FIELDS if t == table and f} | {
        f for t, f in gf.ORDINARY_FIELDS if t == table
    }
    missing = _columns(table) - named
    assert not missing, f"{table}: classify {sorted(missing)} in governance_fields"
    both = {f for t, f in gf.GOVERNED_FIELDS if t == table} & {
        f for t, f in gf.ORDINARY_FIELDS if t == table
    }
    assert not both, f"{table}: {sorted(both)} is both governed and ordinary"


def test_every_governance_table_has_a_key_in_its_order_by() -> None:
    assert set(gf.TABLE_KEYS) == set(gf.GOVERNANCE_TABLES)
    for table, spec in gf.TABLE_KEYS.items():
        m = re.search(
            rf"CREATE TABLE IF NOT EXISTS {re.escape(table)}\n\(.*?\n\)\nENGINE = (\w+).*?"
            r"ORDER BY \(?([^)\n]*)\)?\n",
            SCHEMA,
            re.S,
        )
        assert m, table
        assert m.group(1).startswith("Replacing"), table
        order = [c.strip().strip("`") for c in m.group(2).split(",")]
        assert list(spec.names) == order, (table, order)


# The DEFAULTs that are a column type's empty value, which an omitted column reads as
# anyway; a Postgres array's is '{}'.
_EMPTY_DEFAULTS = frozenset({"''", "0", "0.", "false", "[]", "map()", "NULL"})


def _compared(table: str) -> set[str]:
    """The columns the guard compares: the governed and the write-once ones."""
    return {f for t, f in gf.GOVERNED_FIELDS if t == table} | {
        f for (t, f), why in gf.ORDINARY_FIELDS.items() if t == table and why == gf.WRITE_ONCE
    }


def _defaults(table: str, columns: list[tuple[str, str]]) -> dict[str, Any]:
    """The DEFAULT of each compared column of `columns` that is not its type's empty value."""
    return {
        name: text[1:-1] if text.startswith("'") else json.loads(text)
        for name, rest in columns
        if name in _compared(table)
        and (m := re.search(r" DEFAULT ('[^']*'|[^\s,]+)", rest))
        and (text := m[1]) not in _EMPTY_DEFAULTS
        and not (text == "'{}'" and "[] " in rest)
    }


@pytest.mark.parametrize("table", sorted(gf.TABLE_KEYS))
def test_a_tables_defaults_are_its_schema_defaults(table: str) -> None:
    """Each governed or write-once column whose DEFAULT is not its type's empty value is in
    the table's `defaults` with that value, and no other column is: the guard reads a
    column a committed row omits as what the insert commits."""
    assert dict(gf.TABLE_KEYS[table].defaults) == _defaults(table, _column_lines(table))


@pytest.mark.parametrize(
    "table", sorted(t for t, spec in gf.TABLE_KEYS.items() if spec.in_postgres)
)
def test_a_postgres_head_commits_the_tables_defaults(table: str) -> None:
    """Under the Postgres authority a head commits an omitted column at its DEFAULT in
    schemas/pg_migrations, and the grant head at its own (`pg_grants.head_values`): the
    table's `defaults`, as in ClickHouse."""
    defaults = dict(gf.TABLE_KEYS[table].defaults)
    assert _defaults(table, pg_column_lines(table)) == defaults
    if table == "loom.namespace_grants":
        head = {c: v for c, v in pg_grants._DEFAULTS.items() if c in _compared(table) and v}
        assert head == defaults


def test_an_expected_governance_table_is_classified_once_it_exists() -> None:
    """A table a later change creates as a governance table: once its DDL is in the schema,
    its columns are classified and it is no longer expected."""
    for table in gf.EXPECTED_GOVERNANCE_TABLES:
        assert f"CREATE TABLE IF NOT EXISTS {table}\n" not in SCHEMA, (
            f"{table} exists: classify its columns in GOVERNED_FIELDS and ORDINARY_FIELDS"
        )
        assert table not in gf.GOVERNANCE_TABLES


def test_the_exclusion_kinds_are_the_rule_kinds() -> None:
    assert tuple(gf.EXCLUSION_RULE_KINDS) == tuple(RULE_KINDS)


def test_the_role_order_is_the_grant_roles() -> None:
    assert gf._GRANT_ROLES == GRANT_ROLES


@pytest.mark.parametrize("name", sorted(set(gf.GOVERNED_SETTINGS) - set(gf.PENDING_SETTINGS)))
def test_a_governed_setting_reads_its_default(name: str) -> None:
    rule = gf.GOVERNED_SETTINGS[name]
    default = Settings.model_fields[name].default
    assert gf.canon(rule.default) == gf.canon(default), name


def _setting_gaps(
    governed: Collection[str], pending: Mapping[str, str], defined: Collection[str]
) -> list[str]:
    """Where the governed settings and the catalog disagree: a governed key the catalog
    lacks and `PENDING_SETTINGS` does not name, and a pending key the catalog defines."""
    gaps = [
        f"{name} is governed but not in the catalog: define it or list it in PENDING_SETTINGS"
        for name in sorted(set(governed) - set(defined) - set(pending))
    ]
    return gaps + [
        f"{name} is in the catalog: take it out of PENDING_SETTINGS ({by})"
        for name, by in sorted(pending.items())
        if name in defined
    ]


def test_a_governed_setting_is_in_the_catalog_or_pending() -> None:
    """Once the catalog defines a pending setting, the change that defines it takes its key
    out of `PENDING_SETTINGS`, and its rule applies from that change on."""
    assert set(gf.PENDING_SETTINGS) <= set(gf.GOVERNED_SETTINGS)
    assert not _setting_gaps(gf.GOVERNED_SETTINGS, gf.PENDING_SETTINGS, Settings.model_fields)


def test_the_catalog_check_names_each_gap() -> None:
    gaps = _setting_gaps(["lost", "landed"], {"landed": "per-item reads"}, ["landed"])
    assert gaps == [
        "lost is governed but not in the catalog: define it or list it in PENDING_SETTINGS",
        "landed is in the catalog: take it out of PENDING_SETTINGS (per-item reads)",
    ]


def test_every_override_limit_is_filed_on_an_org_or_the_deployment() -> None:
    rules = [rule for _, rule in gf.OVERRIDE_LIMITS.values()] + [*gf.QUOTA_UNIT_RULES.values()]
    for rule in rules:
        assert rule.kind == "limit" and rule.filed_on in ("org", "deployment"), rule


# -- effects ------------------------------------------------------------------------------


def _grant(**kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "subject": "user:ada@example.com",
        "role": "writer",
        "status": "active",
        "pending_role": None,
        "pending_since": None,
        "granted_at": NOW,
        "granted_by": "user:bo@example.com",
        "revoked_at": None,
        "version": 1,
        **kw,
    }


def test_a_new_live_grant_widens() -> None:
    found = classify("loom.namespace_grants", None, _grant())
    assert not found.restrictive
    assert found.widening == {"role": {"old": "", "new": "writer"}}
    assert found.filed_on["widening"] == "namespace"


def test_a_revocation_restricts() -> None:
    found = classify(
        "loom.namespace_grants", _grant(), _grant(status="revoked", revoked_at=NOW, version=2)
    )
    # Its expiry too, as every field the grant's liveness governs.
    assert set(found.restrictive) == {"status", "revoked_at", "role", "expires_at"}
    assert not found.widening


@pytest.mark.parametrize("subject", ["user:ada@example.com", "everyone"])
def test_a_new_viewer_grant_widens(subject: str) -> None:
    found = classify("loom.namespace_grants", None, _grant(subject=subject, role="viewer"))
    assert found.widening == {"role": {"old": "", "new": "viewer"}} and not found.restrictive


@pytest.mark.parametrize(
    ("old", "new", "effect"),
    [("viewer", "writer", "widening"), ("admin", "viewer", "restrictive")],
)
def test_a_role_change_has_its_direction(old: str, new: str, effect: str) -> None:
    found = classify("loom.namespace_grants", _grant(role=old), _grant(role=new, version=2))
    assert set(getattr(found, effect)) == {"role"}
    assert not getattr(found, "widening" if effect == "restrictive" else "restrictive")


def test_a_field_class_added_widens_and_one_removed_restricts() -> None:
    before = _grant(field_classes=["contact"])
    found = classify(
        "loom.namespace_grants", before, _grant(field_classes=["contact", "customer_id"])
    )
    assert found.widening == {"field_classes": {"added": ["customer_id"]}}
    assert not found.restrictive
    found = classify("loom.namespace_grants", before, _grant(field_classes=[], version=2))
    assert found.restrictive == {"field_classes": {"removed": ["contact"]}}


def test_an_ordinary_field_records_nothing() -> None:
    found = classify("loom.namespace_grants", _grant(), _grant(granted_by="user:cy", version=9))
    assert not found.restrictive and not found.widening and not found.unclassified


def test_an_unknown_field_is_unclassified() -> None:
    found = classify("loom.namespace_grants", _grant(), _grant(surprise=1))
    assert found.unclassified == ("surprise",)


def test_a_column_the_committed_row_omits_reads_as_its_default() -> None:
    """A grant written without its status commits the column's DEFAULT, 'active', not the
    empty text: over a live grant it changes nothing, its role staying live, over a
    revoked one it is a re-grant, and as a new row it widens by its role."""
    regrant = {k: v for k, v in _grant(version=2).items() if k != "status"}
    found = classify("loom.namespace_grants", _grant(), regrant)
    assert not (found.restrictive or found.widening or found.unclassified or found.unlisted)
    revoked = _grant(status="revoked", revoked_at=NOW)
    found = classify("loom.namespace_grants", revoked, regrant)
    assert set(found.widening) == {"status", "revoked_at", "role", "expires_at"}
    assert not found.unlisted
    assert found.widening["status"] == {"old": "revoked", "new": "active"}
    # A new grant without its status is live, as one that names it is.
    found = classify("loom.namespace_grants", None, regrant)
    assert found.widening == {"role": {"old": "", "new": "writer"}} and not found.restrictive


def _namespace(**kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "visibility": "private",
        "requires_approval": 0,
        "daily_cost_cap_usd": 10.0,
        "active": True,
        "updated_at": NOW,
        **kw,
    }


def test_a_namespace_change_splits_by_effect() -> None:
    found = classify(
        "loom.namespaces",
        _namespace(),
        _namespace(visibility="public", requires_approval=1, daily_cost_cap_usd=5.0),
    )
    assert set(found.widening) == {"visibility"}
    assert set(found.restrictive) == {"requires_approval", "daily_cost_cap_usd"}


def test_an_unset_limit_is_the_unlimited_end() -> None:
    capped = classify("loom.namespaces", _namespace(daily_cost_cap_usd=0), _namespace())
    assert set(capped.restrictive) == {"daily_cost_cap_usd"} and not capped.widening
    lifted = classify("loom.namespaces", _namespace(), _namespace(daily_cost_cap_usd=0))
    assert set(lifted.widening) == {"daily_cost_cap_usd"} and not lifted.restrictive


def test_a_new_private_namespace_records_nothing() -> None:
    found = classify("loom.namespaces", None, _namespace())
    assert not found.restrictive and not found.widening


def test_a_namespace_written_without_its_visibility_is_private() -> None:
    """A namespace written again without `visibility` commits its DEFAULT, 'private', not
    the empty text: over a public one that is a restrictive change."""
    rewritten = {k: v for k, v in _namespace().items() if k != "visibility"}
    found = classify("loom.namespaces", _namespace(visibility="public"), rewritten)
    assert found.restrictive == {"visibility": {"old": "public", "new": "private"}}
    assert not (found.widening or found.unclassified or found.unlisted)


def _hold(**kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "hold_no": 1,
        "state": "active",
        "targets": ["doc:a"],
        "version": 1,
        **kw,
    }


def test_a_placed_hold_restricts_and_a_release_widens() -> None:
    placed = classify("loom.legal_holds", None, _hold())
    assert set(placed.restrictive) == {"row"} and not placed.widening
    released = classify("loom.legal_holds", _hold(), _hold(state="released", version=2))
    assert set(released.widening) == {"state"} and not released.restrictive


def test_a_hold_target_added_restricts() -> None:
    found = classify("loom.legal_holds", _hold(), _hold(targets=["doc:a", "doc:b"], version=2))
    assert found.restrictive == {"targets": {"added": ["doc:b"]}}


def _consent(audiences: list[str], version: int = 1) -> dict[str, Any]:
    return {
        "org": "acme",
        "bot_id": "helpdesk",
        "person_id": "ada@example.com",
        "consent_id": "c" * 32,
        "ns_roles": [("support", "viewer")],
        "audiences": audiences,
        "granted_at": NOW,
        "expires_at": NOW,
        "revoked": 0,
        "revoked_by": "",
        "revoked_at": None,
        "version": version,
    }


@pytest.mark.parametrize(
    ("old", "new", "effect", "fragment"),
    [
        # None binds nothing: the first audience restricts, the last one removed widens.
        ([], ["group:g"], "restrictive", {"added": ["group:g"]}),
        (["group:g"], [], "widening", {"removed": ["group:g"]}),
        (["group:g"], ["group:g", "group:h"], "widening", {"added": ["group:h"]}),
        (["group:g", "group:h"], ["group:g"], "restrictive", {"removed": ["group:h"]}),
    ],
)
def test_a_consents_first_audience_restricts_and_its_last_one_removed_widens(
    old: list[str], new: list[str], effect: str, fragment: dict[str, list[str]]
) -> None:
    found = classify("loom.delegation_consents", _consent(old), _consent(new, version=2))
    assert getattr(found, effect) == {"audiences": fragment}
    assert not getattr(found, "widening" if effect == "restrictive" else "restrictive")
    assert found.filed_on == {effect: "org"}


def test_a_new_consent_that_names_audiences_restricts_nothing_that_existed() -> None:
    """A new row records only what it widens: its first audience narrows no token issued
    before it, since none was."""
    found = classify("loom.delegation_consents", None, _consent(["group:g"]))
    assert found.restrictive == {}
    assert "kind" in found.widening and "audiences" not in found.widening


def test_a_consents_audiences_changed_both_ways_record_each_side() -> None:
    found = classify(
        "loom.delegation_consents", _consent(["group:g"]), _consent(["group:h"], version=2)
    )
    assert found.widening == {"audiences": {"added": ["group:h"]}}
    assert found.restrictive == {"audiences": {"removed": ["group:g"]}}


def test_a_revocation_row_restricts_and_files_on_the_deployment() -> None:
    row = {"jti": "sa:acme", "revoked_at": NOW, "expires_at": NOW, "reason": "", "revoked_by": ""}
    found = classify("loom.revoked_tokens", None, {**row, "issued_before": None})
    assert set(found.restrictive) == {"row"}
    assert found.filed_on["restrictive"] == "deployment"


def _override(kind: str, value: str, deleted: int = 0) -> dict[str, Any]:
    return {"kind": kind, "key": '["acme"]', "value": value, "deleted": deleted}


def test_an_override_limit_compares_its_value() -> None:
    lower = classify(
        "loom.runtime_overrides",
        _override("tenant.quota", '{"limit": 100}'),
        _override("tenant.quota", '{"limit": 50}'),
    )
    assert lower.restrictive == {"value": {"old": 100, "new": 50}} and not lower.widening
    assert lower.filed_on["restrictive"] == "org"


@pytest.mark.parametrize(
    ("old", "new", "effect"),
    [
        (None, '{"limit": 500}', "widening"),  # a first override above the default
        (None, '{"limit": 50}', "restrictive"),
        ('{"limit": 50}', None, "widening"),  # cleared: back to the default
        ('{"limit": 500}', None, "restrictive"),
    ],
)
def test_an_override_compares_with_the_default_its_writer_passes(
    old: str | None, new: str | None, effect: str
) -> None:
    def row(value: str | None) -> dict[str, Any] | None:
        return None if value is None else _override("tenant.quota", value)

    cleared = new is None and _override("tenant.quota", "null", 1)
    found = classify(
        "loom.runtime_overrides", row(old), cleared or row(new), default={"limit": 100}
    )
    assert set(getattr(found, effect)) == {"value"}
    assert not getattr(found, "widening" if effect == "restrictive" else "restrictive")


@pytest.mark.parametrize(
    ("old", "new", "effect"),
    [
        (None, '{"limit": 5}', "widening"),  # room for 5 where the default allows none
        ('{"limit": 5}', None, "restrictive"),  # cleared: back to no room
        ('{"limit": 5}', '{"limit": 3}', "restrictive"),
    ],
)
def test_a_repository_quota_of_zero_is_no_room(
    old: str | None, new: str | None, effect: str
) -> None:
    """A code_repos quota's 0 holds an org to no repository index, the tightest limit, where
    another unit's 0 is no limit (`org_quota.default_limit`)."""

    def row(value: str, deleted: int = 0) -> dict[str, Any]:
        return {**_override("tenant.quota", value, deleted), "key": '["acme", "code_repos"]'}

    found = classify(
        "loom.runtime_overrides",
        None if old is None else row(old),
        row("null", 1) if new is None else row(new),
        default={"limit": 0},
    )
    assert set(getattr(found, effect)) == {"value"}
    assert not getattr(found, "widening" if effect == "restrictive" else "restrictive")
    assert found.filed_on == {effect: "org"}


def test_a_memories_quota_of_zero_is_no_limit() -> None:
    def row(value: str) -> dict[str, Any]:
        return {**_override("tenant.quota", value), "key": '["acme", "memories"]'}

    found = classify("loom.runtime_overrides", None, row('{"limit": 5}'), default={"limit": 0})
    assert set(found.restrictive) == {"value"} and not found.widening


@pytest.mark.parametrize(
    ("capacity", "rate", "restrictive", "widening"),
    [
        (200, 5.0, False, True),  # a burst raised at the same rate
        (50, 5.0, True, False),
        (200, 2.0, True, True),  # a burst raised as the rate is cut
        (100, 5.0, False, False),
    ],
)
def test_a_rate_limit_compares_its_capacity_and_its_rate(
    capacity: int, rate: float, restrictive: bool, widening: bool
) -> None:
    def limit(capacity: int, rate: float) -> dict[str, Any]:
        return _override("ratelimit.org", json.dumps({"capacity": capacity, "rate": rate}))

    found = classify("loom.runtime_overrides", limit(100, 5.0), limit(capacity, rate))
    assert (bool(found.restrictive), bool(found.widening)) == (restrictive, widening)
    if restrictive or widening:
        fields = found.restrictive or found.widening
        assert fields == {
            "value": {
                "old": {"capacity": 100, "rate": 5.0},
                "new": {"capacity": capacity, "rate": rate},
            }
        }


@pytest.mark.parametrize(
    ("old", "new", "restrictive", "widening"),
    [
        ({"rate_per_s": 2}, {"rate_per_s": 2, "burst": 100}, False, True),  # a burst raised
        ({"rate_per_s": 2, "burst": 100}, {"rate_per_s": 2}, True, False),  # back to 2
        ({"rate_per_s": 2}, {"rate_per_s": 4}, False, True),  # its unset burst follows
        ({"daily_requests": 5}, {"daily_requests": 5, "rate_per_s": 1}, True, False),
    ],
)
def test_a_bot_quota_compares_the_sizes_its_buckets_hold(
    old: dict[str, Any], new: dict[str, Any], restrictive: bool, widening: bool
) -> None:
    """A rate's unset burst is stored as the bucket's size (`BotQuota.stored`), so a burst
    set above one second's calls reads as the widening it is."""
    from server.core.bot_quota import parse_quota

    def quota(sent: dict[str, Any]) -> dict[str, Any]:
        parsed = parse_quota(sent)
        assert parsed is not None
        row = _override("ratelimit.subject", json.dumps(parsed.stored()))
        return {**row, "key": '["acme", "b1"]'}

    found = classify("loom.runtime_overrides", quota(old), quota(new))
    assert (bool(found.restrictive), bool(found.widening)) == (restrictive, widening)
    assert set(found.filed_on.values()) == {"org"}


def _setting(name: str, value: Any) -> dict[str, Any]:
    return {"kind": "setting", "key": json.dumps([name]), "value": json.dumps(value), "deleted": 0}


@pytest.mark.parametrize("name", ["self_signup_orgs_per_identity", "self_signup_orgs_per_domain"])
@pytest.mark.parametrize(("old", "new", "effect"), [(5, 0, "widening"), (0, 5, "restrictive")])
def test_a_signup_limit_of_zero_is_no_limit(name: str, old: int, new: int, effect: str) -> None:
    found = classify("loom.runtime_overrides", _setting(name, old), _setting(name, new))
    assert set(getattr(found, effect)) == {"value"}
    assert not getattr(found, "widening" if effect == "restrictive" else "restrictive")


@pytest.mark.parametrize(
    ("old", "new", "effect"),
    [
        (21_600, 86_400, "widening"),
        (86_400, 21_600, "restrictive"),
        (None, 43_200, "widening"),  # a first override above the default
        (43_200, None, "restrictive"),  # cleared: back to the default
    ],
)
def test_raising_the_permission_bound_cap_widens_and_lowering_it_restricts(
    old: int | None, new: int | None, effect: str
) -> None:
    """A higher cap lets a mirrored source trust a copy's access list for longer."""
    name = "knowledge_source_permission_lag_max_seconds"
    cleared = {**_setting(name, None), "value": "null", "deleted": 1}
    found = classify(
        "loom.runtime_overrides",
        None if old is None else _setting(name, old),
        cleared if new is None else _setting(name, new),
        default=21_600,
    )
    assert found.filed_on == {effect: "deployment"}
    assert getattr(found, effect) == {"value": {"old": old or 21_600, "new": new or 21_600}}
    assert not getattr(found, "widening" if effect == "restrictive" else "restrictive")


def test_a_public_mail_domain_added_restricts_and_removed_widens() -> None:
    name = "platform_public_email_domains"
    found = classify(
        "loom.runtime_overrides",
        _setting(name, "mail.example.com,old.example.com"),
        _setting(name, "mail.example.com,new.example.com"),
    )
    assert found.restrictive == {"value": {"added": ["new.example.com"]}}
    assert found.widening == {"value": {"removed": ["old.example.com"]}}


_PER_ITEM = ("off", "people", "any")


@pytest.mark.parametrize(
    ("name", "kind", "lower_restricts", "order"),
    [
        ("knowledge_source_permission_lag_max_seconds", "limit", True, ()),
        ("labels_token_run_window_s", "limit", False, ()),
        ("write_label_max_items", "limit", True, ()),
        ("kept_label_max_items", "limit", True, ()),
        ("knowledge_recall_per_item_default", "rank", True, _PER_ITEM),
        ("knowledge_bulk_per_item_default", "rank", True, _PER_ITEM),
    ],
)
def test_a_knowledge_setting_has_its_rule(
    name: str, kind: str, lower_restricts: bool, order: tuple[str, ...]
) -> None:
    rule = gf.GOVERNED_SETTINGS[name]
    assert (rule.kind, rule.lower_restricts, rule.order) == (kind, lower_restricts, order)
    assert (rule.filed_on, rule.redo) == ("deployment", "/v1/admin/settings.set")


def _effects(found: gf.Classified) -> set[str]:
    return {e for e in ("restrictive", "widening") if getattr(found, e)}


@pytest.mark.parametrize(
    ("name", "low", "high", "raised"),
    [
        ("knowledge_source_permission_lag_max_seconds", 3600, 86_400, "widening"),
        # a longer window attributes more writes to the per-item reads of a run
        ("labels_token_run_window_s", 3600, 86_400, "restrictive"),
        ("write_label_max_items", 16, 64, "widening"),
        ("kept_label_max_items", 1024, 4096, "widening"),
    ],
)
def test_a_knowledge_limit_records_its_direction(
    name: str, low: int, high: int, raised: str
) -> None:
    lowered = "restrictive" if raised == "widening" else "widening"
    table = "loom.runtime_overrides"
    up = classify(table, _setting(name, low), _setting(name, high))
    assert _effects(up) == {raised} and getattr(up, raised) == {"value": {"old": low, "new": high}}
    assert _effects(classify(table, _setting(name, high), _setting(name, low))) == {lowered}
    assert _effects(classify(table, _setting(name, low), _setting(name, low))) == set()


def test_clearing_the_permission_lag_cap_reads_its_default() -> None:
    name = "knowledge_source_permission_lag_max_seconds"
    cleared = {**_setting(name, None), "deleted": 1}
    found = classify("loom.runtime_overrides", _setting(name, 3600), cleared, default=21_600)
    assert found.widening == {"value": {"old": 3600, "new": 21_600}}
    assert not found.restrictive


@pytest.mark.parametrize(
    "name", ["knowledge_recall_per_item_default", "knowledge_bulk_per_item_default"]
)
@pytest.mark.parametrize(("old", "new"), list(itertools.product(_PER_ITEM, repeat=2)))
def test_a_per_item_default_ranks_off_below_people_below_any(name: str, old: str, new: str) -> None:
    found = classify("loom.runtime_overrides", _setting(name, old), _setting(name, new))
    rank = _PER_ITEM.index
    if old == new:
        assert _effects(found) == set()
    else:
        assert _effects(found) == {"widening" if rank(new) > rank(old) else "restrictive"}


@pytest.mark.parametrize("name", ["recall_per_item", "bulk_per_item"])
@pytest.mark.parametrize(("old", "new"), list(itertools.product(("", *_PER_ITEM), repeat=2)))
def test_a_collections_per_item_limit_ranks_and_its_default_records_both(
    name: str, old: str, new: str
) -> None:
    """'' is the deployment's default, which another setting decides: a change to or from it
    may narrow or widen, so it records both."""
    rule = gf.GOVERNED_FIELDS[("loom.namespaces", name)]
    assert (rule.filed_on, rule.redo, rule.default) == ("namespace", "collection.settings_set", "")
    effects, _ = gf.effect_of(rule, old, new)
    rank = _PER_ITEM.index
    if old == new:
        assert effects == set()
    elif "" in (old, new):
        assert effects == {"restrictive", "widening"}
    else:
        assert effects == {"widening" if rank(new) > rank(old) else "restrictive"}


def test_an_override_with_no_default_records_both() -> None:
    found = classify("loom.runtime_overrides", None, _override("budget.op", "250"))
    assert set(found.restrictive) == set(found.widening) == {"value"}


@pytest.mark.parametrize(
    ("old", "new", "restrictive", "widening"),
    [
        (None, {"a": 1}, True, True),  # a value the rule cannot compare: both
        (1, 1, False, False),
    ],
)
def test_effect_of_a_limit(old: Any, new: Any, restrictive: bool, widening: bool) -> None:
    rule = gf.GOVERNED_FIELDS[("loom.org_retention", "retention_days")]
    effects, _ = gf.effect_of(rule, old, new)
    assert ("restrictive" in effects) == restrictive
    assert ("widening" in effects) == widening


def test_canon_makes_equal_values_equal() -> None:
    entry = uuid.UUID("12345678-1234-5678-1234-567812345678")
    assert gf.canon(entry) == gf.canon(str(entry))
    assert gf.canon(NOW) == gf.canon(NOW.replace(tzinfo=UTC))
    assert gf.canon(["b", "a"]) == gf.canon(("b", "a"))
    assert gf.canon({"b": [entry], "a": 2}) == gf.canon({"a": 2, "b": (str(entry),)})


def test_a_naive_limit_reads_as_utc() -> None:
    rule = gf.GOVERNED_FIELDS[("loom.service_accounts", "expires_at")]
    effects, _ = gf.effect_of(rule, NOW, NOW.replace(tzinfo=UTC))
    assert not effects
    effects, _ = gf.effect_of(rule, NOW.replace(tzinfo=UTC), NOW - timedelta(minutes=1))
    assert effects == {"restrictive"}


@pytest.mark.parametrize(
    ("old", "new", "effects"),
    [
        ("inherit", "open", {"widening"}),
        ("closed", "inherit", {"restrictive", "widening"}),  # the org's policy decides
        ("open", "inherit", {"restrictive", "widening"}),
        ("approval", "closed", {"restrictive"}),
    ],
)
def test_a_join_policy_change_has_its_direction(old: str, new: str, effects: set[str]) -> None:
    found = classify("loom.namespaces", _namespace(join_policy=old), _namespace(join_policy=new))
    assert {e for e in ("restrictive", "widening") if getattr(found, e)} == effects


@pytest.mark.parametrize(
    ("old", "new", "effects"),
    [
        ({"ada": 2}, {"ada": 2, "bo": 1}, {"widening"}),  # a superset reach
        ({"ada": 2, "bo": 1}, {"ada": 1}, {"restrictive"}),  # a subset reach
        ({"ada": 2}, {"bo": 2}, {"restrictive", "widening"}),  # incomparable
    ],
)
def test_a_collection_move_compares_the_parents_reach(
    old: dict[str, int], new: dict[str, int], effects: set[str]
) -> None:
    row = {"org": "acme", "namespace": "team/sub", "owner": "", "deleted": 0, "version": 1}
    found = classify(
        "loom.collections", {**row, "parent": ("team", old)}, {**row, "parent": ("lab", new)}
    )
    assert {e for e in ("restrictive", "widening") if getattr(found, e)} == effects
    moved = {"old_parent": "team", "new_parent": "lab"}
    if effects == {"restrictive", "widening"}:
        # Its detach restricts, and its attach under the new parent widens.
        assert found.restrictive["parent"] == {**moved, "new_parent": ""}
        assert found.widening["parent"] == moved
    else:
        assert (found.restrictive or found.widening)["parent"] == moved


def test_a_presence_record_never_carries_the_value() -> None:
    old = _namespace(password_hash="")
    found = classify("loom.namespaces", old, _namespace(password_hash="$argon2id$v=19$secret"))
    assert found.restrictive == {"password_hash": {"set": True}}
    assert "secret" not in json.dumps(found.restrictive)


def _source(config: dict[str, Any], access: str = "namespace") -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "name": "drive",
        "access": access,
        "config_json": json.dumps(config),
    }


@pytest.mark.parametrize("old", ["namespace", "mirrored"])
def test_moving_a_source_to_observed_access_restricts(old: str) -> None:
    found = classify("loom.knowledge_sources", _source({}, old), _source({}, "observed"))
    assert found.restrictive == {"access": {"old": old, "new": "observed"}}
    assert not found.widening and not found.unlisted


@pytest.mark.parametrize("rights", exposure.RIGHTS)
def test_removing_a_sources_upstream_rights_declaration_restricts(rights: str) -> None:
    table = "loom.knowledge_sources"
    field = "upstream_rights"
    declared = {**_source({}), "options_json": json.dumps({field: {"value": rights}})}
    absent = {**_source({}), "options_json": "{}"}
    removed = classify(table, declared, absent)
    assert removed.restrictive == {field: {"old": rights, "new": None}}
    assert not removed.widening and not removed.unlisted and not removed.unclassified
    assert not classify(table, None, absent).unlisted


def test_an_empty_upstream_rights_value_is_not_a_missing_declaration() -> None:
    empty = {**_source({}), "options_json": json.dumps({"upstream_rights": {"value": ""}})}
    found = classify("loom.knowledge_sources", _source({}), empty)
    assert found.unlisted == (("upstream_rights", ""),)


def test_a_value_a_per_value_rule_does_not_list_records_nothing() -> None:
    found = classify("loom.knowledge_sources", _source({}), _source({}, "elsewhere"))
    assert found.unlisted == (("access", "elsewhere"),)
    assert not found.restrictive and not found.widening and not found.unclassified
    new = classify("loom.knowledge_sources", None, _source({}, "elsewhere"))
    assert new.unlisted == (("access", "elsewhere"),) and not new.widening
    rule = gf.GOVERNED_FIELDS[("loom.knowledge_sources", "access")]
    effects, _ = gf.effect_of(rule, "namespace", "elsewhere")
    assert not effects


def test_a_value_listed_with_none_records_nothing_and_is_listed() -> None:
    accepted = classify("loom.namespace_invites", _invite(), _invite(state="accepted"))
    assert not accepted.restrictive and not accepted.widening and not accepted.unlisted


def test_a_new_row_a_row_rule_does_not_record_still_counts_a_value_no_rule_lists() -> None:
    """A hold, invitation or keep-out entry created in a state its rule does not list is
    no live row, so its row rule records nothing; the state still counts."""
    for table, row, listed in (
        ("loom.legal_holds", _hold, "active"),
        ("loom.namespace_invites", _invite, "open"),
        ("loom.speaker_suppressions", _suppression, "active"),
    ):
        found = classify(table, None, row(state="scheduled"))
        assert found.unlisted == (("state", "scheduled"),), table
        assert not found.restrictive and not found.widening, table
        assert not classify(table, None, row(state=listed)).unlisted, table


def _written() -> dict[tuple[str, str], Collection[str | int]]:
    """Every value each `per_value` column's writers commit, from their own constants."""
    invite = Invite("acme", "team", "inv-1", "ada@example.com", "viewer", "user:bo", NOW, 0)
    return {
        ("loom.namespace_grants", "status"): get_args(GrantStatus),
        ("loom.namespaces", "visibility"): get_args(VisibilityStr),
        ("loom.namespaces", "join_policy"): (join_policy.INHERIT, *join_policy.EXPLICIT_POLICIES),
        ("loom.namespaces", "classification"): namespace_classification.CLASSIFICATIONS,
        # The stored words of the rule (schemas/migrations/364_context_plane_columns.sql).
        ("loom.namespaces", "memory_protection"): ("", "people"),
        ("loom.namespaces", "writer_proposals"): ("", "required"),
        ("loom.legal_holds", "state"): HOLD_STATES,
        ("loom.knowledge_sources", "access"): (NAMESPACE_ACCESS, MIRRORED_ACCESS),
        ("loom.knowledge_sources", "group_evidence"): EVIDENCE_MODES,
        ("loom.knowledge_sources", "tier"): ("", *TIERS),
        ("loom.knowledge_sources", "upstream_rights"): exposure.RIGHTS,
        ("loom.code_repos", "classification"): repo_admin._CLASSIFICATIONS,
        ("loom.code_repos", "join_policy"): repo_admin._JOIN_POLICIES,
        ("loom.code_repos", "inherits_trunk_access"): (
            inheritance.NO,
            inheritance.YES,
            inheritance.UNDECIDED,
        ),
        ("loom.code_repos", "org_readable"): (0, 1),
        ("loom.namespace_invites", "state"): (
            invite.state,
            invite.accepted("user:cy").state,
            invite.cancelled().state,
        ),
        # the entry store's own words (server/erasure/store/speaker_suppressions.py)
        ("loom.speaker_suppressions", "state"): ("active", "removed"),
        ("loom.machine_identities", "acting_for"): tuple(bot_flags._ACTING_FOR),
        ("loom.machine_identities", "delegation"): get_args(bot_flags.Delegation),
        ("loom.delegation_consents", "kind"): (
            consent.PERSON,
            consent.ADMIN_GROUP,
            consent.OPT_OUT,
        ),
        # the classes `label_settings._journalled` writes `declassify_role` as
        ("loom.namespace_label_settings", "declassify_role"): ("admin", "group"),
    }


def test_every_value_a_writer_commits_is_listed() -> None:
    """A writer's value missing from its field's rule would be unclassified on every write:
    a new `per_value` field names its writers' values here, and a new value is listed with
    its effect."""
    written = _written()
    per_value = {key for key, rule in gf.GOVERNED_FIELDS.items() if rule.kind == "per_value"}
    assert set(written) == per_value
    for key, values in written.items():
        missing = sorted(set(values) - set(gf.GOVERNED_FIELDS[key].values))
        assert not missing, f"{key}: list {missing} with their effects"


def _consent_row(kind: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "bot_id": "helpdesk",
        "person_id": "" if kind == consent.ADMIN_GROUP else "ada",
        "consent_id": "c" * 32,
        "kind": kind,
        "group_name": "support-team" if kind == consent.ADMIN_GROUP else "",
        "ns_roles": [] if kind == consent.OPT_OUT else [("support", "viewer")],
        "granted_by": "ada",
        "granted_at": NOW,
        "expires_at": NOW + timedelta(days=30),
        "revoked": 0,
        "revoked_by": "",
        "revoked_at": None,
        "version": 1,
        **kw,
    }


@pytest.mark.parametrize("kind", [consent.PERSON, consent.ADMIN_GROUP])
def test_a_new_consent_or_group_consent_widens(kind: str) -> None:
    found = classify("loom.delegation_consents", None, _consent_row(kind))
    assert set(found.widening) == {"kind", "ns_roles"} and not found.restrictive
    assert found.filed_on == {"widening": "org"}
    assert not (found.unclassified or found.unlisted)


def test_a_new_opt_out_restricts() -> None:
    """An opt-out is a row of its own: its creation restricts, as a revoke does, so its
    record is written before it."""
    found = classify("loom.delegation_consents", None, _consent_row(consent.OPT_OUT))
    assert found.restrictive == {"kind": {"old": None, "new": "opt_out"}}
    assert not found.widening and found.filed_on == {"restrictive": "org"}


def test_a_group_consent_is_made_again_by_its_own_op() -> None:
    """A restore that drops a group consent names the op an org admin sets it with again,
    and a person's consent the person's approval."""
    rule = gf.GOVERNED_FIELDS[("loom.delegation_consents", "kind")]
    assert rule.redo_by_value == {
        consent.PERSON: "delegation.grant",
        consent.ADMIN_GROUP: "delegation.admin_consent.set",
    }
    assert rule.filed_on == "org"


def test_a_tombstone_of_a_group_consent_restricts_and_a_later_end_widens() -> None:
    old = _consent_row(consent.ADMIN_GROUP)
    revoked = classify("loom.delegation_consents", old, {**old, "revoked": 1, "version": 2})
    assert set(revoked.restrictive) == {"revoked"} and not revoked.widening
    later = {**old, "expires_at": NOW + timedelta(days=60), "version": 2}
    renewed = classify("loom.delegation_consents", old, later)
    assert set(renewed.widening) == {"expires_at"} and not renewed.restrictive


def test_a_branch_taking_its_trunks_readers_widens_and_leaving_them_restricts() -> None:
    """Fails when a branch's `inherits_trunk_access` changes with no record: 1 lets the
    trunk's readers read the branch, 0 takes them away, and undecided (read as no) records
    nothing until the refresher decides it."""
    key = {"org": "acme", "namespace": "acme-api-dev"}
    undecided = {**key, "inherits_trunk_access": inheritance.UNDECIDED}
    yes = {**key, "inherits_trunk_access": inheritance.YES}
    no = {**key, "inherits_trunk_access": inheritance.NO}
    table = "loom.code_repos"
    assert set(classify(table, undecided, yes).widening) == {"inherits_trunk_access"}
    assert set(classify(table, None, yes).widening) == {"inherits_trunk_access"}
    assert set(classify(table, yes, no).restrictive) == {"inherits_trunk_access"}
    assert set(classify(table, undecided, no).restrictive) == {"inherits_trunk_access"}
    new = classify(table, None, undecided)
    assert not new.widening and not new.restrictive and not new.unlisted


def test_a_paused_assignment_restricts_and_names_the_assignment_key() -> None:
    from server.knowledge.domain.assigned_source import ASSIGNMENT

    assert gf.GOVERNED_FIELDS[("loom.knowledge_sources", "paused")].json_path[1] == ASSIGNMENT
    running = _source({ASSIGNMENT: json.dumps({"paused": False})})
    paused = _source({ASSIGNMENT: json.dumps({"paused": True})})
    assert set(classify("loom.knowledge_sources", running, paused).restrictive) == {"paused"}
    assert set(classify("loom.knowledge_sources", paused, running).widening) == {"paused"}
    assert not classify("loom.knowledge_sources", _source({}), running).widening


def test_discovery_turned_on_widens_and_turned_off_restricts() -> None:
    """Fails when a namespace administrator's `discover_org_wide`, which shows org-wide and
    link-shared copies to every reader their list admits, changes with no record."""
    from server.knowledge.domain.sources import DISCOVER_ORG_WIDE

    rule = gf.GOVERNED_FIELDS[("loom.knowledge_sources", DISCOVER_ORG_WIDE)]
    assert rule.json_path == ("options_json", DISCOVER_ORG_WIDE)
    off = {**_source({}), "options_json": json.dumps({"repo": "acme/docs"})}
    on = {**off, "options_json": json.dumps({"repo": "acme/docs", DISCOVER_ORG_WIDE: True})}
    widened = classify("loom.knowledge_sources", off, on)
    assert widened.widening == {DISCOVER_ORG_WIDE: {"new": True}} and not widened.restrictive
    narrowed = classify("loom.knowledge_sources", on, off)
    assert narrowed.restrictive == {DISCOVER_ORG_WIDE: {"new": False}}
    assert not narrowed.widening
    # A new source records the switch only when it is added on.
    assert set(classify("loom.knowledge_sources", None, on).widening) == {DISCOVER_ORG_WIDE}
    assert not classify("loom.knowledge_sources", None, off).widening


def test_a_mapped_principal_widens_and_an_unmapped_one_restricts() -> None:
    """Fails when a namespace administrator's `reads_as` mapping, which lets a bot read the
    copies whose lists name a mapped principal, changes with no record."""
    from server.knowledge.domain.sources import READS_AS

    rule = gf.GOVERNED_FIELDS[("loom.knowledge_sources", READS_AS)]
    assert rule.json_path == ("options_json", READS_AS)

    def mapped(mapping: dict[str, list[str]]) -> dict[str, Any]:
        options = {"repo": "acme/docs", **({READS_AS: mapping} if mapping else {})}
        return {**_source({}, "mirrored"), "options_json": json.dumps(options)}

    desk = mapped({"desk": ["group:support"]})
    both = mapped({"desk": ["group:support", "user:desk@example.com"]})
    widened = classify("loom.knowledge_sources", desk, both)
    assert widened.widening == {READS_AS: {"added": ["desk:user:desk@example.com"]}}
    assert not widened.restrictive
    narrowed = classify("loom.knowledge_sources", both, mapped({}))
    assert narrowed.restrictive == {
        READS_AS: {"removed": ["desk:group:support", "desk:user:desk@example.com"]}
    }
    assert not narrowed.widening
    # A principal moved to another label is both: a label is a set of bots of its own.
    moved = classify("loom.knowledge_sources", desk, mapped({"triage": ["group:support"]}))
    assert set(moved.restrictive) == set(moved.widening) == {READS_AS}
    # A new source records a mapping only when it is added with one.
    assert set(classify("loom.knowledge_sources", None, desk).widening) == {READS_AS}
    assert READS_AS not in classify("loom.knowledge_sources", None, mapped({})).widening


def test_org_identity_and_org_group_evidence_widen_and_their_removal_restricts() -> None:
    """Fails when a designation of the org's identity source, or a source's group entries
    reading the org's directory, changes with no record: each admits the directory's
    members, and its removal takes them away."""
    from server.knowledge.domain.sources import GROUP_EVIDENCE, ORG_IDENTITY

    def options(**stored: Any) -> dict[str, Any]:
        return {**_source({}, MIRRORED_ACCESS), "options_json": json.dumps(stored)}

    table = "loom.knowledge_sources"
    plain = options()
    designated = options(**{ORG_IDENTITY: True})
    assert set(classify(table, plain, designated).widening) == {"org_identity"}
    assert set(classify(table, designated, plain).restrictive) == {"org_identity"}

    org = options(**{GROUP_EVIDENCE: {"mode": "org", "authoritative_directory": True}})
    own = options(**{GROUP_EVIDENCE: {"mode": "source"}})
    widened = classify(table, plain, org)
    assert set(widened.widening) == {"group_evidence", "group_evidence_authoritative"}
    narrowed = classify(table, org, own)
    assert set(narrowed.restrictive) == {"group_evidence", "group_evidence_authoritative"}
    assert not narrowed.widening


def _invite(**kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "invite_id": "inv-1",
        "email": "ada@example.com",
        "role": "viewer",
        "state": "open",
        "expires_at": NOW,
        "version": 1,
        **kw,
    }


def test_an_invite_widens_while_open() -> None:
    created = classify("loom.namespace_invites", None, _invite())
    assert set(created.widening) == {"row"} and not created.restrictive
    raised = classify("loom.namespace_invites", _invite(), _invite(role="admin", version=2))
    assert set(raised.widening) == {"role"}
    cancelled = classify("loom.namespace_invites", _invite(), _invite(state="cancelled"))
    assert set(cancelled.restrictive) == {"state", "role", "expires_at"}
    # The grant an acceptance creates records the access; the invitation records nothing.
    accepted = classify("loom.namespace_invites", _invite(), _invite(state="accepted"))
    assert not accepted.restrictive and not accepted.widening
    later = classify("loom.namespace_invites", _invite(), _invite(expires_at=NOW + timedelta(1)))
    assert set(later.widening) == {"expires_at"}


def _suppression(**kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team",
        "entry_id": "e-1",
        "erasure_id": uuid.UUID("12345678-1234-5678-1234-567812345678"),
        "email_sha256": "ab" * 32,
        "selected": {},
        "state": "active",
        "version": 1,
        **kw,
    }


def test_a_keep_out_entry_restricts_with_its_row_and_a_removal_widens() -> None:
    created = classify("loom.speaker_suppressions", None, _suppression())
    row = created.restrictive["row"]["row"]
    assert row["erasure_id"] == "12345678-1234-5678-1234-567812345678"
    removed = classify(
        "loom.speaker_suppressions", _suppression(), _suppression(state="removed", version=2)
    )
    assert set(removed.widening) == {"state"} and not removed.restrictive
    # The stored row's UUID and the committed row's text are one value.
    same = _suppression(erasure_id="12345678-1234-5678-1234-567812345678", version=3)
    assert not classify("loom.speaker_suppressions", _suppression(), same).unclassified


def test_a_keep_out_entry_carries_a_long_value_by_its_digest() -> None:
    """A text value holding half a UTF-16 pair, which has no strict UTF-8 form, is hashed
    as `governance_journal.text_field` hashes it."""
    selected = {f"turn-{i:04d}": "ab" * 32 for i in range(300)}
    reference = "ada\ud800" * 300
    created = classify(
        "loom.speaker_suppressions",
        None,
        _suppression(selected=selected, reference=reference),
    )
    row = created.restrictive["row"]["row"]
    assert set(row["selected"]) == {"sha256", "length"} and row["selected"]["length"] == 300
    assert row["reference"] == {
        "sha256": hashlib.sha256(b"ada\xed\xa0\x80" * 300).hexdigest(),
        "length": 1200,
    }
    assert len(json.dumps(row)) < gf._ROW_RECORD_MAX


def test_a_keep_out_entry_carries_the_documents_it_holds_back() -> None:
    """A new entry's document hashes join its row record; a version with one hash removed
    widens by that hash alone, and the same entry saved again records nothing."""
    held = ["aa" * 32, "bb" * 32]
    created = classify("loom.speaker_suppressions", None, _suppression(added_sha256=held))
    assert created.restrictive["row"]["row"]["added_sha256"] == held
    stored = _suppression(added_sha256=held)
    lifted = classify(
        "loom.speaker_suppressions", stored, _suppression(added_sha256=held[:1], version=2)
    )
    assert lifted.widening == {"added_sha256": {"removed": held[1:]}}
    assert not lifted.restrictive and not lifted.unclassified
    again = classify("loom.speaker_suppressions", stored, _suppression(added_sha256=held))
    assert not again.restrictive and not again.widening


def test_a_keep_out_entry_changed_in_place_is_unclassified() -> None:
    found = classify(
        "loom.speaker_suppressions", _suppression(), _suppression(email_sha256="cd" * 32)
    )
    assert found.unclassified == ("email_sha256",)


def test_a_group_change_splits_its_members_by_effect() -> None:
    group = {"org": "acme", "group_id": "g-1", "deleted": 0, "version": 1}
    found = classify(
        "loom.principal_groups",
        {**group, "members": ["user:ada", "user:bo"]},
        {**group, "members": ["user:bo", "user:cy"]},
    )
    assert found.restrictive == {"members": {"removed": ["user:ada"]}}
    assert found.widening == {"members": {"added": ["user:cy"]}}


def _membership(group: str, members: list[str], **kw: Any) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": "team-mirror",
        "source_id": "s-1",
        "group": group,
        "name": "wiki",
        "members": members,
        "read_at": NOW,
        "deleted": False,
        "version": 1,
        **kw,
    }


def test_a_groups_added_member_widens_and_a_removed_one_restricts() -> None:
    found = classify(
        "loom.knowledge_group_members",
        _membership("eng@example.com", ["ana@example.com"]),
        _membership("eng@example.com", ["bo@example.com"], version=2),
    )
    assert found.widening == {"members": {"added": ["bo@example.com"]}}
    assert found.restrictive == {"members": {"removed": ["ana@example.com"]}}


def test_the_over_cap_row_restricts_by_the_readers_it_adds() -> None:
    """Fails when a source's over-cap row (`group` '') is classified as a group: a reader
    it adds loses every group entry of the source, so the change restricts, and one it
    drops is admitted by them again, which widens."""
    everyone = _membership("", ["*"])
    lifted = classify("loom.knowledge_group_members", everyone, _membership("", [], version=2))
    assert lifted.widening == {"members": {"removed": ["*"]}} and not lifted.restrictive
    capped = classify(
        "loom.knowledge_group_members",
        _membership("", []),
        _membership("", ["ana@example.com"], version=2),
    )
    assert capped.restrictive == {"members": {"added": ["ana@example.com"]}}
    assert not capped.widening
    assert capped.filed_on == {"restrictive": "namespace"}


def test_a_new_over_cap_row_restricts_with_its_readers_and_a_tombstone_widens() -> None:
    created = classify("loom.knowledge_group_members", None, _membership("", ["*"]))
    assert created.restrictive == {"row": {"set": True, "row": {"members": ["*"]}}}
    assert not created.widening and not created.unclassified
    tombstoned = classify(
        "loom.knowledge_group_members",
        _membership("", ["ana@example.com"]),
        _membership("", [], deleted=True, version=2),
    )
    assert tombstoned.widening == {
        "members": {"removed": ["ana@example.com"]},
        "deleted": {"new": True},
    }
    assert not tombstoned.restrictive


@pytest.mark.parametrize("kind", sorted(gf.ROW_KINDS))
def test_a_row_kind_rules_every_governed_field_of_its_table(kind: tuple[str, str, str]) -> None:
    """Fails when a row kind leaves out a governed field, which its rows would then never
    record, or names a column the table does not govern, or keys its rows by no key
    column."""
    table, column, _ = kind
    assert column in gf.TABLE_KEYS[table].names
    governed = {field for t, field in gf.GOVERNED_FIELDS if t == table and field}
    assert set(gf.ROW_KINDS[kind]) - {""} == governed


@pytest.mark.parametrize(
    ("table", "row", "filed_on", "place"),
    [
        (
            "loom.namespace_grants",
            {"org": "acme", "namespace": "team"},
            "namespace",
            ("acme", "team"),
        ),
        ("loom.principal_groups", {"org": "acme", "namespace": "team"}, "org", ("acme", "")),
        ("loom.runtime_overrides", {"key": '["acme", "chunks"]'}, "org", ("acme", "")),
        ("loom.revoked_tokens", {"org": "acme"}, "deployment", ("", "")),
    ],
)
def test_a_record_names_the_place_it_is_filed_on(
    table: str, row: dict[str, Any], filed_on: Any, place: tuple[str, str]
) -> None:
    assert gf.record_place(table, row, filed_on) == place


def test_record_key_is_the_table_key() -> None:
    assert gf.record_key("loom.namespace_grants", _grant()) == {
        "org": "acme",
        "namespace": "team",
        "subject": "user:ada@example.com",
    }


def test_a_tier_change_records_both_and_an_override_widens_without_its_reason() -> None:
    """Fails when a source's tier or its override, which decide whether a source of another
    environment syncs, changes with no record, or when the override's reason reaches one."""
    plain = {**_source({}), "tier": "", "tier_override": ""}
    staged = {**plain, "tier": "staging"}
    tiered = classify("loom.knowledge_sources", plain, staged)
    assert tiered.restrictive == tiered.widening == {"tier": {"old": "", "new": "staging"}}
    overridden = {**staged, "tier_override": '{"reason": "a reason"}'}
    widened = classify("loom.knowledge_sources", staged, overridden)
    assert widened.widening == {"tier_override": {"set": True}} and not widened.restrictive
    narrowed = classify("loom.knowledge_sources", overridden, staged)
    assert narrowed.restrictive == {"tier_override": {"set": False}}
    assert "a reason" not in json.dumps([widened.widening, narrowed.restrictive])
    assert not classify("loom.knowledge_sources", None, plain).widening


@pytest.mark.parametrize(("off", "on"), [(0, 1), (False, True)])
def test_a_bot_set_to_keep_contexts_apart_widens_and_cleared_restricts(off: Any, on: Any) -> None:
    """Its writes are then attributed to fewer per-item reads, so more readers read them."""
    row = {"org": "acme", "name": "helper", "isolates_contexts": off, "version": 1}
    found = classify("loom.machine_identities", row, {**row, "isolates_contexts": on, "version": 2})
    assert set(found.widening) == {"isolates_contexts"} and not found.restrictive
    assert found.filed_on["widening"] == "org"
    back = classify(
        "loom.machine_identities", {**row, "isolates_contexts": on}, {**row, "version": 2}
    )
    assert set(back.restrictive) == {"isolates_contexts"} and not back.widening
