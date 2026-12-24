"""The gate of a tracker binding on Loom's store: what a caller reads of it is the read
namespaces it may view (under a narrowed audience, of those the audience reads), their
shadows its label scope admits and the restricted ones among them, fixed once per request
and hashed into the rows cache's key; a grant that could not be verified refuses the read;
the statement runs on Loom's own client, tagged after the request's operation. What a unit
builds from a read of the binding is kept by no cache past the rows cache, and a duplicate
check that read the binding is never replayed."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import authz
from server.core import ch, label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.app import copy_freshness
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from server.tracker.app import loom_gate
from server.tracker.domain import store_loom
from server.tracker.domain.contract import ContractFailed
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.namespaces import tracker_namespace
from server.tracker.store.source import TrackerSource
from tests.unit import _tracker_loom as tl

SPEC = store_loom.default_spec(["team", "vault", "other"])
# The gate's own verdict, before a fixture stands in for it.
_ROW_REACH = authz.row_reach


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


async def test_a_narrowed_audience_leaves_out_a_read_namespace_it_does_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each read namespace's verdict is the gate's, which applies the request's audience:
    under a narrowed one, a read namespace the caller views and the audience does not read
    is left out, as one the caller cannot read."""
    from server.auth import namespace_labels, reach
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo

    async def admitted(*args: Any, **kw: Any) -> None:
        return None  # the caller's own grants and labels admit every read namespace

    async def audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({"team"})

    monkeypatch.setattr(authz, "row_reach", _ROW_REACH)
    monkeypatch.setattr(authz, "_check_caller", admitted)
    monkeypatch.setattr(namespace_labels, "filter_reach", admitted)
    monkeypatch.setattr(reach, "_namespaces", audience_reads)
    group = reach.Audience("group", name="g", sent="group:g")
    set_current_auth(
        AuthInfo(
            subject="sa:reader",
            org=tl.ORG,
            namespaces=tuple(SPEC.read_namespaces),
            roles=(Role.VIEWER,),
            is_service_account=True,
        )
    )
    try:
        own = await loom_gate.read_scope(_cfg())
        with reach.bound(reach.Reach(org=tl.ORG, audience=group)):
            narrowed = await loom_gate.read_scope(_cfg())
            assert reach.withheld_namespaces() == {"vault", "other"}
    finally:
        set_current_auth(None)
    assert own.namespaces == ("other", "team", "vault")
    assert narrowed.namespaces == ("team",) and narrowed.restricted == ()
    assert narrowed.params["lg_ns_all"] == ["team"] and narrowed.digest != own.digest


async def test_a_grant_that_could_not_be_verified_refuses_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    noted: list[bool] = []
    monkeypatch.setattr(loom_gate, "note_answered_unverified", lambda: noted.append(True))
    tl.reach(monkeypatch, {"team": True, "vault": None})
    with pytest.raises(TrackerUnavailable, match="could not be verified"):
        await loom_gate.read_scope(_cfg())
    assert noted == [True]


async def test_a_reply_names_every_namespace_its_items_may_come_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`tracker.item` serves the text of the read namespaces' documents through the tracker
    namespace: the run's record of its reads labels the reply from each read namespace and
    each readable shadow, with every label a row of it may carry, not from the tracker
    namespace alone. A cached read names them too."""
    from server.core import request_work
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers

    team = naming.shadow_of("team")

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={team: (3,)})

    def one_issue(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        row = {"kind": "issue", "source_id": f"{tl.REPO}#7", "title": "widget crash"}
        return [row] if "'issue' AS kind" in sql else []

    monkeypatch.setattr(label_scope, "_loader", load)
    gate = tl.install(monkeypatch, tl.LoomGate(respond=one_issue))
    item = TrackerItemInput(org=tl.ORG, namespace=tl.NAMESPACE, numbers=[7])
    for _ in range(2):
        with request_work.collect_served() as served:
            out = await handlers.handle_tracker_item(item)
        assert [i["title"] for i in out.items] == ["widget crash"]
        assert served.namespaces == {"team", "vault"}
        assert served.fallback_targets == {"team", "vault"}
        assert served.fallback_shadows == {team}
    assert len({s.tag for s in gate.statements}) == len(gate.statements)  # the second, cached


async def test_a_read_scope_that_cannot_be_read_makes_the_read_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable directory or label state answers as the tracker being unavailable,
    the same as for the tracker namespace's own classification read."""
    from server.identity.app import namespace_classification

    async def unreadable(org: str, namespace: str) -> bool:
        raise RuntimeError("directory down")

    monkeypatch.setattr(namespace_classification, "is_restricted", unreadable)
    gate = tl.install(monkeypatch, tl.LoomGate())
    with pytest.raises(TrackerUnavailable, match="read scope: "):
        await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, [1])
    assert gate.statements == []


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


async def test_the_read_namespaces_derived_rules_are_bound_and_hashed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No row stored under a derived rule's name is a link, whichever read finds it: the
    scope carries the names, and a rule registered since gives another digest."""
    plain = await loom_gate.read_scope(_cfg())
    assert plain.rule_names == () and plain.params["lg_rule_names"] == []
    tl.reach(monkeypatch, {"team": True, "vault": True}, restricted=("vault",), rules=("closes",))
    ruled = await loom_gate.read_scope(_cfg())
    assert ruled.rule_names == ("closes",) and ruled.params["lg_rule_names"] == ["closes"]
    assert ruled.digest != plain.digest


async def test_a_document_every_read_withholds_is_read_by_no_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy of a source nobody verified within the bound and a document of a native
    source withheld in a read namespace are left out of every statement's document rows,
    as every other read of the namespace leaves them out: the scope's condition carries
    the withhold's term and its values, gives another digest, and a native withhold's
    statements run as decision statements."""
    seen: list[tuple[str, dict[str, Any], bool]] = []

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any], *, settings: Any) -> Any:
            seen.append((sql, params, ch.decision_reads_var.get()))
            return []

    plain = await loom_gate.read_scope(_cfg())
    assert not plain.decides and "wh_" not in plain.label_sql
    source = "5a1d1b0e-7d5c-4bb0-9f3c-0a1b2c3d4e5f"
    copies = copy_freshness.Withheld(pairs=frozenset({("team", source)}))
    tl.reach(monkeypatch, {"team": True, "vault": True}, restricted=("vault",), held=copies)
    unverified = await loom_gate.read_scope(_cfg())
    assert not unverified.decides and unverified.digest != plain.digest
    assert unverified.label_sql.startswith(f"({plain.label_sql}) AND NOT (")
    assert unverified.params["wh_pairs"] == [("team", source)]
    native = copy_freshness.Withheld(org=tl.ORG, tagged=frozenset({("vault", "source:gh")}))
    tl.reach(monkeypatch, {"team": True, "vault": True}, restricted=("vault",), held=native)
    # built in a task of its own, as a request's first read may build it: the statements
    # of every other task run as decision statements all the same
    scope = await asyncio.create_task(loom_gate.read_scope(_cfg()))
    assert scope.decides and scope.digest not in {plain.digest, unverified.digest}
    assert "NOT (namespace, source_uri) IN (SELECT" in scope.label_sql
    assert scope.params["wh_tagged"] == [("vault", "source:gh")]
    sql, _ = store_loom.rewrite(
        f"SELECT number FROM {store_loom.LOOM_STORE_DB}.github_issues", SPEC, scope
    )
    assert scope.label_sql in sql
    monkeypatch.setattr(ch, "get_client", lambda: Client())
    await loom_gate.query_rows(
        sql, {}, scope=scope, tag="items", max_execution_s=2.0, query_settings=None
    )
    await loom_gate.query_rows(
        sql, {}, scope=plain, tag="items", max_execution_s=2.0, query_settings=None
    )
    assert [decision for _, _, decision in seen] == [True, False]
    assert seen[0][1]["wh_tagged"] == [("vault", "source:gh")]


async def test_a_withhold_state_that_was_not_read_leaves_out_what_it_could_not_judge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copy stamps that were not read leave out every copy address of the read namespaces,
    and withhold cards that were not read every document there with a `source:` tag: the
    scope's condition carries each term and its values, neither refuses the read, and only
    the second, a native withhold, makes the statements decision statements."""
    plain = await loom_gate.read_scope(_cfg())
    stamps = copy_freshness.Withheld(unread=frozenset({"team", "vault"}))
    tl.reach(monkeypatch, {"team": True, "vault": True}, restricted=("vault",), held=stamps)
    copies = await loom_gate.read_scope(_cfg())
    assert not copies.decides and copies.digest != plain.digest
    assert copies.label_sql.startswith(f"({plain.label_sql}) AND NOT (")
    assert "namespace IN {wh_unread:Array(String)}" in copies.label_sql
    assert copies.params["wh_unread"] == ["team", "vault"]
    cards = copy_freshness.Withheld(org=tl.ORG, unread_native=frozenset({"vault"}))
    tl.reach(monkeypatch, {"team": True, "vault": True}, restricted=("vault",), held=cards)
    native = await asyncio.create_task(loom_gate.read_scope(_cfg()))
    assert native.decides and native.digest not in {plain.digest, copies.digest}
    assert "NOT (namespace, source_uri) IN (SELECT" in native.label_sql
    assert native.params["wh_unread_native"] == ["vault"]
    assert native.params["wh_tagged"] == [] and "wh_unread" not in native.params


async def test_the_withhold_is_asked_of_the_read_namespaces_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A derived shadow's name is reserved, so no withhold is read for it: the gate asks
    `copy_freshness.withheld` of the read namespaces the caller may view, not of their
    shadows."""
    asked: list[list[str]] = []

    async def withheld(org: str, namespaces: list[str]) -> copy_freshness.Withheld:
        asked.append(list(namespaces))
        return copy_freshness.Withheld()

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={naming.shadow_of("team"): (3,)})

    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(label_scope, "_loader", load)
    scope = await loom_gate.read_scope(_cfg())
    assert scope.shadows == (naming.shadow_of("team"),)
    assert asked == [["team", "vault"]]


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


async def test_a_cached_read_renders_no_statement(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = tl.install(monkeypatch, tl.LoomGate())
    rendered: list[str] = []
    rewrite = store_loom.rewrite

    def counted(sql: str, *args: Any, **kwargs: Any) -> Any:
        rendered.append(sql)
        return rewrite(sql, *args, **kwargs)

    monkeypatch.setattr(store_loom, "rewrite", counted)
    for _ in range(2):  # the second read is a hit of the rows cache
        await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, [1])
    assert len(rendered) == len(gate.statements) == 2


async def test_a_read_of_the_binding_is_kept_by_no_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its rows follow the caller's reach and the documents an erasure removes: what a unit
    builds from them, a stored brief or a memo, is not kept, a hit of the rows cache's
    included."""
    gate = tl.install(monkeypatch, tl.LoomGate())
    for _ in range(2):  # the second read is a hit of the rows cache
        with degradations.unit():
            await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, [1])
            assert not degradations.keepable()
    assert len(gate.statements) == 2  # one per family, both of the first read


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


def test_a_duplicate_check_that_read_a_binding_on_loom_is_never_replayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its answer follows the caller's read scope and the documents an erasure removes,
    which no remembered digest records: it is not kept, and one kept before its tracker
    namespace read Loom's store is not replayed."""
    from server.tracker.app import dupcheck

    monkeypatch.setattr("server.auth.context.current_caller", lambda: ("alice", tl.ORG))
    draft = "reader crash after the widget upgrade"
    dupcheck._RECENT.clear()
    try:
        dupcheck.remember_answer(tl.ORG, "code-a", draft, "answer", read=[tl.NAMESPACE])
        assert dupcheck.recent_answer(tl.ORG, "code-a", draft, "") is None
        tl.bind(monkeypatch, tl.loom_row(namespace="qa-elsewhere"))  # no binding reads it
        dupcheck.remember_answer(tl.ORG, "code-a", draft, "answer", read=[tl.NAMESPACE])
        assert dupcheck.recent_answer(tl.ORG, "code-a", draft, "") == "answer"
        tl.bind(monkeypatch, tl.loom_row())
        assert dupcheck.recent_answer(tl.ORG, "code-a", draft, "") is None
    finally:
        dupcheck._RECENT.clear()
