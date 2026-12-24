"""The gate of a tracker binding on Loom's store: what a caller reads of it is the read
namespaces it may view, their shadows its label scope admits and the restricted ones
among them, fixed once per request and hashed into the rows cache's key; a grant that
could not be verified refuses the read; the statement runs on Loom's own client, tagged after
the request's operation."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import ch, label_scope, naming
from server.core.label_scope import LabelScope
from server.settings import settings
from server.tracker.app import loom_gate
from server.tracker.domain import store_loom
from server.tracker.domain.contract import ContractFailed
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.namespaces import tracker_namespace
from server.tracker.store.source import TrackerSource
from tests.unit import _tracker_loom as tl

SPEC = store_loom.default_spec(["team", "vault", "other"])


def _cfg() -> Any:
    cfg = tracker_namespace(tl.ORG, tl.NAMESPACE)
    assert cfg is not None and cfg.store == "loom"
    return cfg


@pytest.fixture(autouse=True)
def _bound(monkeypatch: pytest.MonkeyPatch) -> None:
    tl.bind(monkeypatch, tl.loom_row(spec=SPEC))
    tl.reach(monkeypatch, {"team": True, "vault": True}, restricted=("vault",))


async def test_a_caller_reads_the_read_namespaces_it_may_view() -> None:
    scope = await loom_gate.read_scope(_cfg())
    assert scope.namespaces == ("team", "vault")
    assert scope.restricted == ("vault",)
    assert scope.params["lg_ns_all"] == ["team", "vault"]
    assert scope.params["lg_restricted"] == ["vault"]
    assert scope.params["lg_org"] == tl.ORG
    assert "other" not in str(scope.params) and "other" not in scope.label_sql
    assert scope.prefixes == {
        "issue": ("github://acme/widgets/issues/",),
        "change": ("github://acme/widgets/pull/",),
    }


async def test_a_caller_who_views_no_read_namespace_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tl.reach(monkeypatch, {})
    scope = await loom_gate.read_scope(_cfg())
    assert scope.namespaces == () and scope.label_sql == "0"
    assert scope.params["lg_ns_all"] == []


async def test_a_readable_shadow_is_read_and_a_restricted_ones_items_are_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        shadows = {naming.shadow_of(t): (3,) for t in targets or ()}
        return LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", load)
    scope = await loom_gate.read_scope(_cfg())
    team, vault = naming.shadow_of("team"), naming.shadow_of("vault")
    assert scope.shadows == (team, vault)
    assert scope.params["lg_ns_all"] == ["team", "vault", team, vault]
    assert scope.params["lg_restricted"] == sorted(["vault", vault])


async def test_a_capped_shadow_the_condition_admits_is_read_and_private(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A capped shadow lists no label set: the condition judges its sets in SQL, so the
    scope reads it as a shadow of its target all the same."""
    vault = naming.shadow_of("vault")

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(
            targets=targets,
            capped=frozenset({vault}),
            org=org,
            admit=label_scope.AdmitContext(allowed=frozenset({"vault#1"})),
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    scope = await loom_gate.read_scope(_cfg())
    assert vault in scope.params.values()  # the condition admits it
    assert scope.shadows == (vault,)
    assert scope.params["lg_ns_all"] == ["team", "vault", vault]
    assert scope.params["lg_restricted"] == sorted(["vault", vault])


async def test_a_grant_that_could_not_be_verified_refuses_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[bool] = []
    monkeypatch.setattr(loom_gate, "note_answered_unverified", lambda: noted.append(True))
    tl.reach(monkeypatch, {"team": True, "vault": None})
    with pytest.raises(TrackerUnavailable, match="could not be verified"):
        await loom_gate.read_scope(_cfg())
    assert noted == [True]


async def test_no_signed_in_caller_reads_where_auth_is_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "auth_required", True)
    with pytest.raises(TrackerUnavailable, match="signed-in caller"):
        await loom_gate.read_scope(_cfg())


async def test_the_digest_follows_everything_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = await loom_gate.read_scope(_cfg())
    assert (await loom_gate.read_scope(_cfg())).digest == first.digest
    tl.reach(monkeypatch, {"team": True})
    narrower = await loom_gate.read_scope(_cfg())
    tl.reach(monkeypatch, {"team": True, "vault": True})
    standard = await loom_gate.read_scope(_cfg())  # vault no longer restricted
    assert len({first.digest, narrower.digest, standard.digest}) == 3


async def test_an_unparsed_spec_is_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    tl.bind(monkeypatch, tl.loom_row(raw_spec='{"read_namespaces": []}'))
    cfg = _cfg()
    assert cfg.store_spec is None and not loom_gate.configured(cfg)
    with pytest.raises(ContractFailed):
        await loom_gate.ensure(cfg)
    tl.install(monkeypatch, tl.LoomGate())
    with pytest.raises(TrackerUnavailable, match="does not parse"):
        await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, [1])


async def test_a_statement_runs_on_loom_s_client_under_the_binding_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, dict[str, Any], dict[str, Any], str]] = []

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any], *, settings: Any) -> Any:
            seen.append((sql, params, settings, ch.current_query_tag()))
            return [{"n": 1}]

    monkeypatch.setattr(ch, "get_client", lambda: Client())
    scope = await loom_gate.read_scope(_cfg())
    with ch.query_tag("tracker.item r1"):
        rows = await loom_gate.query_rows(
            "SELECT 1", {"a": 1}, scope=scope, tag="items", max_execution_s=2.0, query_settings=None
        )
    assert rows == [{"n": 1}]
    sql, params, query_settings, tag = seen[0]
    assert tag == "tracker.item r1 tracker.loom_store.items"
    assert params["a"] == 1 and params["lg_ns_all"] == ["team", "vault"]
    assert query_settings == {"max_execution_time": 2.0}


async def test_two_callers_never_share_a_cached_read(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tl.install(monkeypatch, tl.LoomGate())

    async def read() -> None:
        await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, [1])

    await read()
    await read()
    assert len(gate.statements) == 2  # one per family, the second read from the cache
    tl.reach(monkeypatch, {"team": True})  # another caller
    await read()
    assert len(gate.statements) == 4
    monkeypatch.setattr(settings, "tracker_loom_store_cache_ttl_s", 0.0)
    await read()
    assert len(gate.statements) == 6


async def test_two_callers_never_share_the_error_names_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error names come from item bodies, which differ by caller over Loom's store."""
    from server.tracker.store.source import embed

    embed._ERROR_NAMES.clear()
    gate = tl.install(monkeypatch, tl.LoomGate())

    async def read() -> None:
        await TrackerSource(tl.ORG, tl.NAMESPACE).error_name_codes(tl.ORG, tl.NAMESPACE)

    await read()
    await read()
    assert len(gate.statements) == 1
    tl.reach(monkeypatch, {"team": True})  # a narrower caller reads its own bodies
    await read()
    assert len(gate.statements) == 2
    embed._ERROR_NAMES.clear()


async def test_an_external_report_cached_under_the_name_never_rewrites_a_loom_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A binding that was external keeps its report cached under the same name: a read
    over Loom's store renders the projections, never that report's mapping."""
    from server.tracker.store.source import contract_reports

    class Stale:
        def rewrite(self, sql: str, db: str) -> str:
            raise AssertionError("an external report rewrote a read over Loom's store")

    monkeypatch.setattr(contract_reports, "cached", lambda credential: Stale())
    gate = tl.install(monkeypatch, tl.LoomGate())
    await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, [1])
    assert gate.statements and all("FROM loom.documents" in s.sql for s in gate.statements)
