"""An entity catalogue's pure rules: the checks of a declaration against its spec and
kind, the records a run's rows give (declared columns only, the first row of a key, every
refusal counted and no value kept), what a leg's outcome means for a run, and the state
row a run, a failure and a missed declaration leave."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import keyed_hash
from server.core.datetimes import iso_utc_ms
from server.knowledge.domain import entity_catalog as ec
from server.knowledge.domain.catalogue_declaration import CatalogueDeclaration
from server.knowledge.domain.entity_catalog import CatalogState, CatalogueRef, PartitionState
from server.live.domain.model import LegResult, Operation, Param, ResultTable
from server.memory.domain.entity_kinds import PUT_ROWS_MAX, EntitySpec

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
SERVICE = EntitySpec(
    key_pattern="[a-z][a-z0-9-]{1,62}",
    names=["title"],
    match_keys=[{"name": "repo_url"}],  # type: ignore[list-item]
    context=["team"],
    identity_attributes=["tier"],
)
DECL = CatalogueDeclaration.model_validate(
    {
        "operation": "services",
        "entity_kind": "service",
        "columns": {
            "key": "id",
            "names": ["title"],
            "aliases": ["former_id"],
            "match_keys": {"repo_url": "repo"},
            "attributes": {"tier": "tier"},
        },
        "partition_column": "region",
        "identity_attributes": ["tier"],
    }
)


@pytest.fixture(autouse=True)
def entity_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)


def _op(
    *params: Param,
    columns: tuple[str, ...] = ("id", "title", "former_id", "repo", "tier", "region"),
    audience: tuple[str, ...] = (),
) -> Operation:
    return Operation(
        id="services",
        kind="query",
        title="Services",
        description="",
        audience=audience,
        body={"sql": "SELECT 1"},
        params=params,
        columns=tuple((c, "String") for c in columns),
    )


def _codes(decl: CatalogueDeclaration = DECL, **kw: Any) -> list[str]:
    args: dict[str, Any] = {
        "kind": SERVICE,
        "op": _op(),
        "credential_mode": "service",
        "namespace": "eng",
    } | kw
    return [p.code for p in ec.validate_declaration(decl, **args)]


def _decl(**changes: Any) -> CatalogueDeclaration:
    return CatalogueDeclaration.model_validate({**DECL.model_dump(), **changes})


# ---- a declaration's checks


def test_a_declaration_a_catalogue_can_run_has_no_problem() -> None:
    assert _codes() == []
    assert _codes(state=CatalogState(state="fresh", entity_kind="service")) == []
    # A parameter with a default is no obstacle: the run sends none.
    assert _codes(op=_op(Param(name="limit", type="int", required=False))) == []


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        ({"op": None}, "catalogue_operation_unknown"),
        (
            {"op": _op(Param(name="since", type="string", required=True))},
            "catalogue_operation_parameters",
        ),
        # Its records would reach every reader of the namespace.
        ({"op": _op(audience=("role:admin",))}, "catalogue_operation_audience"),
        ({"op": _op(audience=("subject:sam@example.com",))}, "catalogue_operation_audience"),
        ({"credential_mode": "connected"}, "catalogue_needs_service_identity"),
        ({"credential_mode": "obo"}, "catalogue_needs_service_identity"),
        ({"kind": None}, "catalogue_kind_unknown"),
        # Its records are of another kind, which nothing would retire.
        ({"state": CatalogState(entity_kind="host")}, "catalogue_kind_changed"),
        ({"op": _op(columns=("id", "title"))}, "catalogue_column_unknown"),
    ],
)
def test_each_problem_of_the_spec_and_the_registration(kw: dict[str, Any], code: str) -> None:
    assert code in _codes(**kw)


def test_a_catalogue_stores_only_the_kinds_identity_attributes() -> None:
    """Fails when a declaration could copy a column the kind does not hold as identity."""
    decl = _decl(
        columns={**DECL.columns.model_dump(), "attributes": {"tier": "tier", "owner": "title"}},
        identity_attributes=["tier", "owner"],
    )
    assert _codes(decl) == ["catalogue_attribute_not_identity"]
    unmapped = _decl(identity_attributes=["tier", "team"])
    assert _codes(unmapped) == ["catalogue_attribute_unmapped"]


def test_a_match_key_the_kind_does_not_declare_is_refused() -> None:
    decl = _decl(columns={**DECL.columns.model_dump(), "match_keys": {"ticket": "repo"}})
    assert _codes(decl) == ["catalogue_match_key_unknown"]


def test_each_problem_names_its_operation_and_never_a_row_value() -> None:
    found = ec.validate_declaration(DECL, None, None, "obo", "eng")
    assert {p.operation for p in found} == {"services"}
    assert all(p.text.startswith("catalogue services: ") for p in found)


def test_the_declared_columns_are_every_column_a_run_reads() -> None:
    assert ec.declared_columns(DECL) == {"id", "title", "former_id", "repo", "tier", "region"}


# ---- a run's rows as records


def _project(rows: Sequence[Mapping[str, Any]], decl: CatalogueDeclaration = DECL) -> ec.Projected:
    """`project_rows` of `rows` as a leg's table holds them: every column any row names,
    each row's cells in that order."""
    columns = list(dict.fromkeys(c for r in rows for c in r))
    return ec.project_rows(
        columns, [tuple(r.get(c) for c in columns) for r in rows], decl, SERVICE, "acme"
    )


def _row(key: str, **cells: Any) -> dict[str, Any]:
    base = {
        "id": key,
        "title": f"Service {key}",
        "tier": "1",
        "region": "north",
        "note": "do-not-copy",
    }
    return base | cells


def test_a_run_keeps_only_the_declared_columns() -> None:
    """Fails when a column the declaration does not name reaches a record."""
    out = _project([_row("api", repo="https://git.example.com/api")])
    (rec,) = out.records
    assert rec.key == "api"
    assert rec.names == ("Service api",)
    assert rec.attributes == (("tier", "1"),)
    assert rec.partition == "north"
    assert len(rec.match_keys) == 1
    assert "do-not-copy" not in repr(out)
    assert out.partitions == {"north": 1}


def test_the_first_row_of_a_key_wins() -> None:
    rows = [_row("api", tier="1"), _row("api", tier="2"), _row("web")]
    out = _project(rows)
    assert [(r.key, r.attributes) for r in out.records] == [
        ("api", (("tier", "1"),)),
        ("web", (("tier", "1"),)),
    ]
    assert out.counts["duplicate_key"] == 1


def test_a_refused_row_is_counted_under_its_reason_and_kept_out() -> None:
    rows = [
        _row("Not A Key!"),
        _row("bob@example.com"),
        _row("api", tier="ops@example.com"),
        _row("web", former_id="line\nbreak"),
        _row("db"),
    ]
    out = _project(rows)
    assert [r.key for r in out.records] == ["db"]
    assert out.counts["key_invalid"] == 1
    assert out.counts["contact_in_clear"] == 2
    assert out.counts["alias_invalid"] == 1


def test_an_alias_is_an_address_of_the_kind_and_a_contact_alias_is_dropped() -> None:
    out = _project([_row("api", former_id="legacy-api"), _row("web", former_id="ann@example.com")])
    assert [r.aliases for r in out.records] == [("entity:service/legacy-api",), ()]
    assert out.counts["contact"] == 1


def test_cells_are_read_as_text_and_an_empty_one_as_absent() -> None:
    out = _project([_row("api", tier=2, region=None, title=True)])
    (rec,) = out.records
    assert rec.attributes == (("tier", "2"),)
    assert rec.names == ("true",)
    assert rec.partition == ""
    assert out.partitions == {"": 1}


def test_a_declaration_without_a_partition_column_is_one_partition() -> None:
    decl = _decl(partition_column=None)
    out = _project([_row("api"), _row("web", region="south")], decl)
    assert out.partitions == {"": 2}


def test_only_the_records_the_write_took_count_in_their_partition() -> None:
    rows = [_row("api"), _row("web"), _row("db", region="south")]
    out = _project(rows)
    kept = ec.accepted(out, {1, 2})
    assert kept.partitions == {"north": 1, "south": 0}
    assert kept.records == out.records


class _Watched(tuple[Any, ...]):
    """A row that notes the position of every cell read."""

    read: set[int]

    def __getitem__(self, i: Any) -> Any:
        self.read.add(i)
        return super().__getitem__(i)


def test_a_run_reads_no_cell_of_an_undeclared_column() -> None:
    """Fails when a cell of a column the declaration does not name is read, or a cell is
    taken for another column than its own."""
    columns = ["note", "id", "secret", "tier", "title", "region"]
    row = _Watched(("do-not-copy", "api", "hidden", "1", "API", "north"))
    row.read = set()
    (rec,) = ec.project_rows(columns, [row], DECL, SERVICE, "acme").records
    assert row.read == {1, 3, 4, 5}
    assert (rec.key, rec.names, rec.attributes, rec.partition) == (
        "api",
        ("API",),
        (("tier", "1"),),
        "north",
    )


# ---- a leg's outcome


def _leg(
    state: str, *, reason: str | None = None, rows: int = 1, exact: bool = True, table: bool = True
) -> LegResult:
    held = (
        ResultTable(
            columns=(("id", "String"),),
            rows=tuple(("a",) for _ in range(rows)),
            total=rows,
            total_exact=exact,
        )
        if table
        else None
    )
    return LegResult(
        id="l1",
        namespace="eng",
        registration_id="r1",
        source_name="inventory",
        engine="clickhouse",
        operation_id="services",
        credential_mode="service",
        state=state,  # type: ignore[arg-type]
        reason=reason,
        rows=rows,
        bytes=0,
        locators=(),
        table=held,
    )


@pytest.mark.parametrize(
    ("leg", "code"),
    [
        (_leg("searched"), ""),
        # Short of the run's row bound with more upstream: a mapped operation's own max_rows.
        (_leg("searched", exact=False), "operation_cap"),
        (_leg("searched", table=False), "failed"),
        # cut at the engine's own bound, short of the run's
        (_leg("partial"), "operation_cap"),
        (_leg("cut_off", reason="bytes"), "too_large"),
        (_leg("cut_off", reason="deadline"), "timeout"),
        (_leg("cut_off", reason="series"), "operation_cap"),
        (_leg("rate_limited"), "rate_limited"),
        (_leg("unavailable", reason="breaker_open"), "unavailable"),
        (_leg("skipped", reason="budget"), "unavailable"),
        (_leg("refused", reason="registration_refused"), "refused"),
        (_leg("not_found"), "not_found"),
    ],
)
def test_a_run_that_did_not_read_the_whole_catalogue_is_a_failure(
    leg: LegResult, code: str
) -> None:
    assert ec.classify(leg) == code


def test_a_run_at_or_past_the_record_bound_is_cut() -> None:
    """Fails when a run its own row bound cut reads as one the operation's bound cut, whose
    sentence would send the admin to a bound that is not the one hit."""
    assert ec.classify(_leg("searched", rows=PUT_ROWS_MAX + 1)) == "row_cap"
    assert ec.classify(_leg("searched", rows=PUT_ROWS_MAX, exact=False)) == "row_cap"
    assert ec.classify(_leg("searched", rows=PUT_ROWS_MAX)) == ""
    assert ec.classify(_leg("searched", rows=PUT_ROWS_MAX - 1, exact=False)) == "operation_cap"


def test_every_failure_code_has_a_sentence() -> None:
    codes = {"row_cap", "operation_cap", "too_large", "too_many_partitions", "timeout"}
    codes |= {"rate_limited", "unavailable", "refused", "not_found", "busy", "limit"}
    codes |= {"kind_removed", "failed"}
    codes.add("kind_changed")
    assert set(ec.ERROR_TEXT) == codes
    assert all(text.endswith(".") for text in ec.ERROR_TEXT.values())


def test_a_run_too_big_is_told_to_narrow_or_split_the_operation() -> None:
    """Fails when the advice for a run past a bound is a partition column, which labels the
    rows of the one call and changes neither their count nor their bytes."""
    for code in ("row_cap", "operation_cap", "too_large"):
        assert "partition column" not in ec.ERROR_TEXT[code]
        assert "each declared as its own catalogue" in ec.ERROR_TEXT[code]


def test_a_run_past_the_partition_bound_is_told_a_way_out_that_holds_nothing() -> None:
    """Fails when the advice for too_many_partitions is another partition column alone: a
    column change holds every partition of the earlier column, so a run past the bound
    fails again before it holds any, and nothing can be confirmed."""
    text = ec.ERROR_TEXT["too_many_partitions"]
    assert "Restore the earlier partition column" in text
    assert "remove the catalogue from the spec and declare it again once it is removed" in text


def test_a_run_its_operations_own_bound_cut_names_that_bound() -> None:
    """Fails when a mapped catalogue cut at its operation's max_rows reads as one past the
    run's own bound of PUT_ROWS_MAX rows, which it never reached."""
    text = ec.ERROR_TEXT["operation_cap"]
    assert "max_rows" in text and "max_result_bytes" in text
    assert f"{PUT_ROWS_MAX:,}" not in text


# ---- the state row


def test_a_catalogue_is_due_when_never_run_asked_for_respecified_or_past_its_refresh() -> None:
    ran = CatalogState(spec_digest="d1", last_attempt_at=iso_utc_ms(NOW - timedelta(seconds=600)))
    assert ec.is_due(None, "d1", NOW, 3600)
    assert not ec.is_due(ran, "d1", NOW, 3600)
    assert ec.is_due(ran, "d1", NOW, 600)
    assert ec.is_due(ran, "d2", NOW, 3600)
    assert ec.is_due(ran.model_copy(update={"requested": True}), "d1", NOW, 3600)
    assert ec.is_due(ran.model_copy(update={"last_attempt_at": ""}), "d1", NOW, 3600)


def _applied(
    state: CatalogState,
    projected: ec.Projected,
    at: datetime,
    refused: dict[str, int] | None = None,
) -> CatalogState:
    """`state` after a run the removal guard judged at the default keep ratio."""
    outcome = ec.guard(projected.partitions, state, 0.5, 0, at)
    return ec.after_success(state, projected, refused or {}, outcome, at, "d1", DECL)


def _accepted() -> CatalogState:
    out = _project([_row("api"), _row("web", region="south")])
    return _applied(CatalogState(), out, NOW)


def test_a_failed_run_waits_for_the_next_refresh_and_two_make_it_stale() -> None:
    """Fails when a failing catalogue is run again every pass, or a failure moves a count."""
    first = ec.after_failure(_accepted(), "timeout", NOW, "d1", "service")
    assert (first.state, first.failures, first.last_error) == ("fresh", 1, "timeout")
    assert first.last_attempt_at == iso_utc_ms(NOW)
    assert not ec.is_due(first, "d1", NOW + timedelta(seconds=60), 3600)
    second = ec.after_failure(first, "row_cap", NOW + timedelta(hours=1), "d1", "service")
    assert (second.state, second.failures, second.last_error) == ("stale", 2, "row_cap")
    assert second.partitions == _accepted().partitions
    assert second.rows == 2


def test_a_failure_under_a_newly_approved_spec_waits_for_the_next_refresh() -> None:
    """Fails when a catalogue whose approved spec changed is run again on every pass while
    its runs under the new spec fail."""
    accepted = _accepted()
    assert ec.is_due(accepted, "d2", NOW + timedelta(seconds=60), 3600)
    failed = ec.after_failure(
        accepted, "rate_limited", NOW + timedelta(seconds=60), "d2", "service"
    )
    assert failed.spec_digest == "d2"
    assert not ec.is_due(failed, "d2", NOW + timedelta(seconds=120), 3600)
    assert ec.is_due(failed, "d2", NOW + timedelta(seconds=3660), 3600)
    assert (failed.rows, failed.partitions) == (accepted.rows, accepted.partitions)


def test_a_run_holds_the_partitions_it_shrank_and_keeps_their_counts() -> None:
    """Fails when a partition a run returned no row of loses its baseline or its count
    instead of being held."""
    state = _accepted()
    assert (state.state, state.rows, state.failures) == ("fresh", 2, 0)
    assert state.partitions["north"] == PartitionState(
        rows=1, baseline=1, accepted_at=iso_utc_ms(NOW)
    )
    later = NOW + timedelta(hours=1)
    smaller = _project([_row("api", region="south")])
    after = _applied(
        ec.after_failure(state, "timeout", NOW, "d1", "service"),
        smaller,
        later,
        {"foreign_origin": 2},
    )
    assert after.partitions["north"] == state.partitions["north"]
    assert after.held == {"north": ec.HeldPartition(proposed=0, first_held_at=iso_utc_ms(later))}
    assert after.partitions["south"] == PartitionState(
        rows=1, baseline=1, accepted_at=iso_utc_ms(later)
    )
    assert (after.failures, after.last_error, after.state) == (0, "", "held")
    assert after.dropped == {"foreign_origin": 2}
    assert after.rows == 2


@pytest.mark.parametrize("column", ["tier", None])
def test_a_run_under_another_partition_column_holds_the_earlier_partitions(
    column: str | None,
) -> None:
    """Fails when a run under another partition column drops the partitions counted under
    the earlier one: their records would stay live with no partition left to retire
    them."""
    state = _accepted()
    assert (state.entity_kind, state.partition_column) == ("service", "region")
    decl = _decl(partition_column=column)
    out = _project([_row("api"), _row("web"), _row("db", tier="2")], decl)
    later = NOW + timedelta(hours=1)
    outcome = ec.guard(out.partitions, state, 0.5, 0, later)
    after = ec.after_success(state, out, {}, outcome, later, "d2", decl)
    assert set(after.held) == {"north", "south"}
    assert set(after.partitions) == set(out.partitions) | {"north", "south"}
    assert (after.entity_kind, after.partition_column) == ("service", column or "")


def test_the_partitions_after_a_run_count_those_the_guard_holds() -> None:
    """Fails when the partition bound counts only the run's own, so a partition column
    whose values change from run to run grows the state row's held partitions without
    end."""
    state = _accepted()
    assert set(state.partitions) == {"north", "south"}
    out = _project([_row("api", region="east"), _row("web", region="south")])
    held = ec.guard(out.partitions, state, 0.5, 0, NOW)
    assert set(held.held) == {"north"} and ec.partitions_after(held) == 3
    assert ec.partitions_after(ec.guard(out.partitions, CatalogState(), 0.5, 0, NOW)) == 2
    # A keep ratio of 0 holds nothing, so north leaves the state and does not count.
    assert ec.partitions_after(ec.guard(out.partitions, state, 0, 0, NOW)) == 2


def test_a_missed_declaration_is_removed_only_on_a_second_miss_a_refresh_later() -> None:
    state = _accepted()
    first = ec.after_miss(state, NOW, 3600)
    assert first is not None and first.missing_since == iso_utc_ms(NOW)
    assert first.state == "fresh"
    assert ec.after_miss(first, NOW + timedelta(seconds=60), 3600) is None
    removed = ec.after_miss(first, NOW + timedelta(seconds=3600), 3600)
    assert removed is not None and removed.state == "removed"
    # Its records retire with the removal, so it keeps no count of them.
    assert (removed.rows, removed.partitions) == (0, {})
    assert removed.removed_at == iso_utc_ms(NOW + timedelta(seconds=3600))
    assert ec.after_miss(removed, NOW + timedelta(days=1), 3600) is None


def test_a_removed_catalogue_declared_again_waits_for_its_first_run() -> None:
    """Fails when a catalogue an approved spec declares again keeps reading removed, on
    the pass that finds it or after a failed first run."""
    removed = _accepted().model_copy(update={"state": "removed", "missing_since": "x"})
    found = ec.after_found(removed)
    assert found is not None and (found.state, found.missing_since) == ("first_run", "")
    assert found.rows == removed.rows
    missed = _accepted().model_copy(update={"missing_since": "x"})
    again = ec.after_found(missed)
    assert again is not None and (again.state, again.missing_since) == ("fresh", "")
    assert ec.after_found(_accepted()) is None
    failed = ec.after_failure(removed, "rate_limited", NOW, "d2", "service")
    assert (failed.state, failed.failures) == ("first_run", 1)


def test_a_removed_catalogue_declared_again_keeps_the_kind_of_records_it_holds() -> None:
    """Fails when a catalogue found again keeps its removal, or the kind of records that
    are all gone: its operation could then never carry another kind."""
    at = iso_utc_ms(NOW)
    removed = _accepted().model_copy(update={"state": "removed", "removed_at": at})
    found = ec.after_found(removed)
    assert found is not None
    assert (found.entity_kind, found.removed_at, found.purged) == ("service", "", False)
    purged = ec.after_found(removed.model_copy(update={"purged": True}))
    assert purged is not None and (purged.entity_kind, purged.purged) == ("", False)
    assert not ec.kind_changed(purged, "host")


def test_a_key_a_later_build_adds_to_the_state_survives_a_rewrite() -> None:
    stored = CatalogState.model_validate_json('{"state": "fresh", "held_until": "x"}')
    again = ec.after_failure(stored, "timeout", NOW, "d1", "service")
    assert '"held_until":"x"' in again.model_dump_json()


def test_the_lease_names_hold_no_tenant_value() -> None:
    ref = CatalogueRef("acme", "eng", "inventory", "d1", DECL)
    assert ref.key == "inventory:services"
    assert ref.origin == "catalog:inventory/services"
    for name in (ec.run_lease(ref), ec.state_lease("acme", "eng", ref.key)):
        assert not any(part in name for part in ("acme", "eng", "inventory", "services"))
    assert ec.run_lease(ref) != ec.run_lease(CatalogueRef("acme", "ops", "inventory", "d1", DECL))
    assert ec.state_lease("acme", "eng", ref.key).startswith("entity-catalog-state:")
