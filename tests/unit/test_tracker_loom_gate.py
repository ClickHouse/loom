"""The gate of a tracker binding on Loom's store: what a caller reads of it is the read
namespaces it may view (under a narrowed audience, of those the audience reads), their
shadows its label scope admits and the restricted ones among them, fixed once per request
and hashed into the rows cache's key; a grant that could not be verified refuses the read,
and so does a field class hidden from the request in a read namespace it views, while a
scope asked for counts is built;
the statement runs on Loom's own client, tagged after the request's operation. What a unit
builds from a read of the binding is kept by no cache past the rows cache, and a duplicate
check that read the binding is never replayed."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import authz
from server.core import ch, label_scope, naming
from server.core.errors import AuthInsufficientError
from server.core.field_classes import Declaration, Held
from server.core.label_scope import LabelScope
from server.knowledge.app import copy_freshness, field_masking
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
from tests.unit._field_class_world import classed_world

SPEC = store_loom.default_spec(["team", "vault", "other"])
# The gate's own verdict, before a fixture stands in for it.
_ROW_REACH = authz.row_reach
# A read namespace the caller views declares a classed field; no class is held unless a
# test sets one.
CLASSED = Declaration("vault", "customer", "customer_id", "facet:gh/r1")
NOTE = "tracker: field_class_not_granted ("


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


async def test_a_relation_registry_that_cannot_be_read_makes_the_read_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable relation registry refuses the read rather than binding no derived
    rule's name, which would serve a row stored under one as a link."""

    async def unreadable(org: str, namespace: str) -> Any:
        raise RuntimeError("registry down")

    monkeypatch.setattr(loom_gate, "load_relations", unreadable)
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


# --- a field class hidden from the request -------------------------------------------


async def test_a_read_is_refused_where_a_field_class_is_hidden_from_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statements project titles, text and facet values in SQL and mask none: a read
    namespace the caller views that declares a class the request does not read refuses
    the read, before any scope state is read and before a namespace counts as served."""
    from server.core import request_work

    classed_world(monkeypatch, [CLASSED])
    labelled: list[Any] = []
    scope = label_scope.scope

    async def recorded(org: str, targets: Any) -> LabelScope:
        labelled.append(targets)
        return await scope(org, targets)

    monkeypatch.setattr(label_scope, "scope", recorded)
    degradations.begin()
    with request_work.collect_served() as served, pytest.raises(TrackerUnavailable) as refused:
        await loom_gate.read_scope(_cfg())
    text = str(refused.value)
    assert "'vault'" in text and "'customer_id'" in text
    (note,) = degradations.current()
    # names this short fit a note's bound whole
    assert note.startswith(NOTE) and "'vault'" in note and "'customer_id'" in note
    assert served.namespaces == set() and labelled == []


async def test_a_request_that_reads_every_class_reads_the_binding_under_the_same_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grant that lists the class and an admin's own read get the scope a binding with
    no declaration gets: the rows cache needs no key part for the classes."""
    plain = await loom_gate.read_scope(_cfg())
    world = classed_world(monkeypatch, [CLASSED])
    for held in (Held(False, frozenset({"customer_id"})), Held(True)):
        world.held["vault"] = held
        scope = await loom_gate.read_scope(_cfg())
        assert scope.namespaces == ("team", "vault") and scope.digest == plain.digest


async def test_a_class_of_a_read_namespace_the_caller_does_not_view_refuses_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    classed_world(monkeypatch, [Declaration("other", "customer", "customer_id", "facet:gh/r1")])
    tl.reach(monkeypatch, {"team": True})
    degradations.begin()
    scope = await loom_gate.read_scope(_cfg())
    assert scope.namespaces == ("team",) and degradations.current() == []


async def test_a_cached_row_reaches_no_request_the_class_is_hidden_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scope is asked before the rows cache: a row a holder of the class cached is
    not read by a request the class is hidden from."""
    world = classed_world(monkeypatch, [CLASSED])
    world.held["vault"] = Held(False, frozenset({"customer_id"}))
    gate = tl.install(monkeypatch, tl.LoomGate())

    async def read() -> None:
        await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, [1])

    await read()
    await read()
    assert len(gate.statements) == 2  # one per family, the second read from the cache
    world.held.clear()  # another request, which reads no class
    with pytest.raises(TrackerUnavailable, match="'customer_id'"):
        await read()
    assert len(gate.statements) == 2


async def test_tracker_item_answers_unavailable_and_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app import handlers

    def one_issue(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        row = {"kind": "issue", "source_id": f"{tl.REPO}#7", "title": "ACME-7 cannot sign in"}
        return [row] if "'issue' AS kind" in sql else []

    classed_world(monkeypatch, [CLASSED])
    gate = tl.install(monkeypatch, tl.LoomGate(respond=one_issue))
    degradations.begin()
    out = await handlers.handle_tracker_item(
        TrackerItemInput(org=tl.ORG, namespace=tl.NAMESPACE, numbers=[7])
    )
    assert out.tracker_unavailable and out.items == []
    assert "ACME-7" not in out.model_dump_json()
    (note,) = degradations.current()
    assert note.startswith(NOTE) and gate.statements == []


async def test_a_duplicate_check_reads_a_hidden_class_refusal_as_a_tracker_that_cannot_serve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal carries no cause and no context, so a duplicate check's leg classifies
    it as a plain `TrackerUnavailable` of the same text: unavailable, and not run again."""
    from server.tracker.app import dupcheck_legs

    classed_world(monkeypatch, [CLASSED])
    degradations.begin()
    with pytest.raises(TrackerUnavailable) as refused:
        await loom_gate.read_scope(_cfg())
    e = refused.value
    assert e.__cause__ is None and e.__context__ is None
    plain = dupcheck_legs.Failure("unavailable", dupcheck_legs.MESSAGES["unavailable"], False)
    assert dupcheck_legs.classify(TrackerUnavailable(str(e))) == plain
    assert dupcheck_legs.classify(e) == plain


async def test_a_refusal_with_no_text_refuses_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 403 decides, not its text: one that carries no text refuses the read and
    leaves its note."""

    async def refuse(org: str, namespaces: Any, op: str) -> None:
        raise AuthInsufficientError("")

    monkeypatch.setattr(field_masking, "refuse_hidden", refuse)
    degradations.begin()
    with pytest.raises(TrackerUnavailable) as refused:
        await loom_gate.read_scope(_cfg())
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    (note,) = degradations.current()
    assert note == "tracker: field_class_not_granted"


async def test_field_classes_that_cannot_be_read_make_the_read_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Declarations that cannot be read refuse the read, as every other state the scope
    could not read does."""

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    gate = tl.install(monkeypatch, tl.LoomGate())
    with pytest.raises(TrackerUnavailable, match="read scope: "):
        await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, [1])
    assert gate.statements == []


async def test_a_class_hidden_where_a_role_could_not_be_read_makes_the_read_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A class hidden from the request in a read namespace whose classes were read while a
    role they rest on could not be refuses the read as declarations that cannot be read
    do: no statement is sent and no `field_class_not_granted` note is left."""
    world = classed_world(monkeypatch, [CLASSED])
    world.unverified.add("vault")
    gate = tl.install(monkeypatch, tl.LoomGate())
    degradations.begin()
    with pytest.raises(TrackerUnavailable, match="read scope: ") as refused:
        await TrackerSource(tl.ORG, tl.NAMESPACE).items_by_number(tl.ORG, tl.NAMESPACE, [1])
    assert isinstance(refused.value.__cause__, field_masking.FieldClassesUnavailable)
    assert gate.statements == []
    noted = degradations.current()
    assert not [n for n in noted if n.startswith("tracker: field_class_not_granted")]


async def test_a_caller_who_views_no_read_namespace_is_asked_no_field_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No declaration is read for a caller who views no read namespace: it gets the empty
    scope while the declarations cannot be read, with no note."""

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    tl.reach(monkeypatch, {})
    degradations.begin()
    scope = await loom_gate.read_scope(_cfg())
    assert scope.namespaces == () and degradations.current() == []


async def test_a_grant_that_could_not_be_verified_refuses_before_a_field_class_is_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read namespace whose grant could not be verified refuses first: the read says so
    and marks the answer unverified, and no field class is asked of the read namespaces
    the caller views."""
    noted: list[bool] = []
    monkeypatch.setattr(loom_gate, "note_answered_unverified", lambda: noted.append(True))
    classed_world(monkeypatch, [Declaration("team", "customer", "customer_id", "facet:gh/r1")])
    tl.reach(monkeypatch, {"team": True, "vault": None})
    degradations.begin()
    with pytest.raises(TrackerUnavailable, match="could not be verified"):
        await loom_gate.read_scope(_cfg())
    assert noted == [True] and degradations.current() == []


async def test_a_scope_for_counts_is_built_where_a_class_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statements run under a scope asked for counts select no value, so it is built
    for a request the class is hidden from, with no note."""
    plain = await loom_gate.read_scope(_cfg())
    classed_world(monkeypatch, [CLASSED])
    degradations.begin()
    scope = await loom_gate.read_scope(_cfg(), counts=True)
    assert scope.namespaces == ("team", "vault") and scope.digest == plain.digest
    assert degradations.current() == []


async def test_an_admins_read_through_a_bot_or_for_an_audience_that_lacks_the_class_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The classes a request reads are those every party of the read reads
    (`field_access.held`, not stood in here): an admin's own read gets its scope, and the
    same read narrowed to an audience, or run through a bot, that lacks the class is
    refused."""
    from server.auth import field_access, reach, sharing
    from server.core import grant_cache
    from server.core.field_classes import OrgClasses
    from tests.unit.principals import acting_as, principal

    async def org_classes(org: str) -> OrgClasses:
        return OrgClasses.build([Declaration("team", "customer", "customer_id", "facet:gh/r1")])

    async def no_grant(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, classes={})

    async def nobody(*args: Any) -> None:
        return None

    async def no_class(*args: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(field_masking, "org_classes", org_classes)
    monkeypatch.setattr(grant_cache, "grant_map", no_grant)
    monkeypatch.setattr(authz, "subject_grant_role", nobody)
    monkeypatch.setattr(sharing, "granted_classes", no_class)
    monkeypatch.setattr(field_access, "inheriting_creator", nobody)
    tl.reach(monkeypatch, {"team": True})  # the admin verdict too
    admin = {"org": tl.ORG, "namespaces": ("team",), "subject": "u1", "service_account": False}
    group = reach.Reach(org=tl.ORG, audience=reach.Audience("group", name="g", sent="group:g"))
    names = "'team' has a field of the class 'customer_id'"
    with acting_as(principal("admin", **admin)):
        assert (await loom_gate.read_scope(_cfg())).namespaces == ("team",)
        with reach.bound(group), pytest.raises(TrackerUnavailable, match=names):
            await loom_gate.read_scope(_cfg())
    with acting_as(principal("admin", impersonated_by="sa:helper", **admin)) as auth:
        through_bot = reach.for_token(auth, tl.ORG)
        with reach.bound(through_bot), pytest.raises(TrackerUnavailable, match=names):
            await loom_gate.read_scope(_cfg())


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
