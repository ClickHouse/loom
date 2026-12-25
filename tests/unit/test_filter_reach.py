"""The label step of the gate (`namespace_labels.filter_reach`): a namespace whose settings
carry a default label is served only to a request that holds every namespace the label
names. A caller who does not read one is refused as for a namespace that does not exist; a
caller who reads them all while the request's audience does not is refused as withheld for
the label, and only that refusal is noted. A label namespace's own default label is never
applied, each label namespace is checked once per request, and auth off admits every
namespace."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz, context, namespace_labels, reach
from server.auth.context import set_current_auth
from server.auth.fail_closed import answered_unverified
from server.auth.jwt import AuthInfo
from server.core import grant_cache, request_work
from server.operations.base import Role

ORG = "acme"


def _token(subject: str = "ana") -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=("*",), roles=(Role.WRITER,), is_service_account=False
    )


class Gate:
    """What the caller's own check answers for each label namespace (None: unverified),
    which of them the audience does not read, and each check asked."""

    def __init__(self) -> None:
        self.own: dict[str, bool | None] = {"k": True, "m": True}
        self.cut: set[str] = set()
        self.asked: list[str] = []


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> Gate:
    """`t` is labelled `k` and `m`, `u` is labelled `k`, and `k` is labelled `t`."""
    g = Gate()
    rows = [
        {"namespace": "t", "default_label": ["k", "m"]},
        {"namespace": "u", "default_label": ["k"]},
        {"namespace": "k", "default_label": ["t"]},
    ]

    async def load(org: str) -> namespace_labels._OrgState:
        return namespace_labels._state_of(rows)

    async def claims_reach(auth: Any, org: str, namespace: str, *_: Any) -> bool | None:
        # The caller's own check alone, as the real one: it takes no label step.
        g.asked.append(namespace)
        return g.own.get(namespace, False)

    async def audience_withholds(org: str, namespace: str) -> bool:
        return reach.narrowed() and namespace in g.cut

    grant_cache.clear()
    set_current_auth(None)
    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    monkeypatch.setattr(authz, "audience_withholds", audience_withholds)
    yield g
    set_current_auth(None)
    grant_cache.clear()


async def test_a_request_holding_every_label_namespace_is_admitted(gate: Gate) -> None:
    await namespace_labels.filter_reach(_token(), ORG, "t", Role.VIEWER)
    assert sorted(gate.asked) == ["k", "m"]


async def test_a_namespace_with_no_default_label_takes_no_check(gate: Gate) -> None:
    await namespace_labels.filter_reach(_token(), ORG, "team", Role.ADMIN)
    assert gate.asked == []


async def test_a_label_namespace_the_audience_does_not_read_is_withheld(gate: Gate) -> None:
    gate.cut = {"m"}
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        with pytest.raises(namespace_labels.LabelWithheld) as refused:
            await namespace_labels.filter_reach(_token(), ORG, "t", Role.VIEWER)
        assert reach.withheld_namespaces(reason="labelled_namespace") == {"t"}
        assert reach.withheld_namespaces(reason="audience") == frozenset()
    assert isinstance(refused.value, reach.AudienceWithheld)
    assert (
        refused.value.reason == "labelled_namespace" and reach.AudienceWithheld.reason == "audience"
    )


async def test_a_label_namespace_the_caller_does_not_read_reads_as_missing(gate: Gate) -> None:
    gate.own["m"] = False
    gate.cut = {"k"}
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        with pytest.raises(PermissionError) as refused:
            await namespace_labels.filter_reach(_token(), ORG, "t", Role.VIEWER)
        assert reach.withheld_namespaces() == frozenset()
    assert not isinstance(refused.value, reach.AudienceWithheld)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.WRITER, Role.ADMIN])
async def test_the_refusal_reads_as_the_gates_for_the_role_asked(gate: Gate, role: Role) -> None:
    gate.own["k"] = False
    auth = _token()
    with pytest.raises(PermissionError) as refused:
        await namespace_labels.filter_reach(auth, ORG, "t", role)
    assert str(refused.value) == authz._missing_words(auth, role, ORG, "t")


async def test_a_label_namespaces_own_default_label_is_not_applied(gate: Gate) -> None:
    """`k` is labelled `t`, which is labelled `k`: checking `k` for `t` asks nothing of
    `t`, so the cycle refuses no one."""
    await namespace_labels.filter_reach(_token(), ORG, "t", Role.VIEWER)
    assert sorted(gate.asked) == ["k", "m"]


async def test_each_label_namespace_is_checked_once_per_request(gate: Gate) -> None:
    auth = _token()
    set_current_auth(auth)
    await namespace_labels.filter_reach(auth, ORG, "t", Role.VIEWER)
    await namespace_labels.filter_reach(auth, ORG, "u", Role.WRITER)
    await namespace_labels.filter_reach(auth, ORG, "t", Role.ADMIN)
    assert sorted(gate.asked) == ["k", "m"]

    set_current_auth(_token("bo"))  # the next principal checks again
    await namespace_labels.filter_reach(_token("bo"), ORG, "u", Role.VIEWER)
    assert sorted(gate.asked) == ["k", "k", "m"]


async def test_a_principal_bound_without_set_current_auth_checks_again(gate: Gate) -> None:
    """A principal bound straight on the context variable, as a probe binds its viewer,
    never reads the answers kept for the one bound before it."""
    ana, bo = _token(), _token("bo")
    set_current_auth(ana)
    await namespace_labels.filter_reach(ana, ORG, "u", Role.VIEWER)
    gate.own["k"] = False
    bound = context.current_auth_var.set(bo)
    try:
        with pytest.raises(PermissionError):
            await namespace_labels.filter_reach(bo, ORG, "u", Role.VIEWER)
    finally:
        context.current_auth_var.reset(bound)
    assert gate.asked == ["k", "k"]


async def test_a_check_before_the_audience_is_bound_never_admits_under_it(gate: Gate) -> None:
    """The gate may check a label namespace before it binds the request's audience (a
    branch name resolved first): the caller's own answer is kept, and the audience bound
    later is asked at each check."""
    auth = _token()
    set_current_auth(auth)
    gate.own["t"] = True
    gate.cut = {"m"}
    await namespace_labels.filter_reach(auth, ORG, "t", Role.VIEWER)
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        with pytest.raises(namespace_labels.LabelWithheld):
            await namespace_labels.filter_reach(auth, ORG, "t", Role.VIEWER)
        assert await namespace_labels.hidden_names(auth, ORG) == ["t"]
    assert sorted(gate.asked) == ["k", "m", "t"]


async def test_an_unverified_check_holds_nothing_and_is_asked_again(gate: Gate) -> None:
    auth = _token()
    set_current_auth(auth)
    gate.own["k"] = None
    with pytest.raises(PermissionError):
        await namespace_labels.filter_reach(auth, ORG, "u", Role.VIEWER)
    gate.own["k"] = True
    await namespace_labels.filter_reach(auth, ORG, "u", Role.VIEWER)
    assert gate.asked == ["k", "k"]


async def test_an_unverified_check_refuses_as_missing_and_notes_nothing(gate: Gate) -> None:
    """`m` could not be checked and the audience cuts `k`: the caller may not read `m`, so
    `t` is refused as a missing name, not as withheld for its label, and nothing is
    counted."""
    gate.own["m"] = None
    gate.cut = {"k"}
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        with pytest.raises(PermissionError) as refused:
            await namespace_labels.filter_reach(_token(), ORG, "t", Role.VIEWER)
        assert reach.withheld_namespaces() == frozenset()
    assert not isinstance(refused.value, reach.AudienceWithheld)


async def test_one_name_is_admitted_refused_or_undecided_as_a_listing_judges_it(
    gate: Gate,
) -> None:
    """`admits` answers None where only a check that could not be verified stands in the
    way, False where a label namespace is refused for sure or the audience cuts one, and
    True for a namespace held or with no default label, and with auth off."""
    auth = _token()
    set_current_auth(auth)
    assert await namespace_labels.admits(auth, ORG, "t", keep="labels") is True
    assert await namespace_labels.admits(auth, ORG, "team", keep="labels") is True
    assert await namespace_labels.admits(None, ORG, "t", keep="labels") is True
    set_current_auth(auth)  # a new request, which checks each label namespace again
    gate.own["m"] = None
    assert await namespace_labels.admits(auth, ORG, "t", keep="labels") is None
    set_current_auth(auth)
    gate.own["k"] = False
    assert await namespace_labels.admits(auth, ORG, "t", keep="labels") is False
    set_current_auth(auth)
    gate.own = {"k": True, "m": True}
    gate.cut = {"m"}
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        assert await namespace_labels.admits(auth, ORG, "t", keep="labels") is False


async def test_a_listing_that_hid_a_name_for_an_unverified_check_is_marked(gate: Gate) -> None:
    """`hidden_names` hides a namespace whose label namespace could not be checked, and
    marks the request's answer as the server's."""
    auth = _token()
    set_current_auth(auth)
    request_work.begin()
    gate.own["m"] = None
    assert await namespace_labels.hidden_names(auth, ORG) == ["k", "t"]
    assert answered_unverified()


async def test_a_listing_counts_a_name_hidden_for_its_label_alone_as_the_gate_does(
    gate: Gate,
) -> None:
    """Under an audience that reads `t`, `u` and `k` and not `m`: `t` is hidden for `m`,
    and counted, since the gate would refuse it at the label step alone. With `t` cut by
    the audience too, `t` is not counted (the audience step refuses it first), and `k`,
    labelled `t`, is hidden and counted in its place."""
    auth = _token()
    set_current_auth(auth)
    gate.own["t"] = True
    gate.cut = {"m"}
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        assert await namespace_labels.hidden_names(auth, ORG) == ["t"]
        assert reach.withheld_counts() == {"labelled_namespace": 1}
        assert reach.withheld_namespaces("labelled_namespace") == {"t"}
    gate.cut = {"m", "t"}
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        assert await namespace_labels.hidden_names(auth, ORG) == ["k", "t"]
        assert reach.withheld_namespaces("labelled_namespace") == {"k"}


async def test_a_name_the_caller_does_not_read_is_hidden_and_not_counted(gate: Gate) -> None:
    auth = _token()
    set_current_auth(auth)
    gate.cut = {"m"}
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        assert await namespace_labels.hidden_names(auth, ORG) == ["k", "t"]
        assert reach.withheld_counts() == {}


async def test_a_listing_of_some_names_judges_those_alone(gate: Gate) -> None:
    auth = _token()
    set_current_auth(auth)
    gate.own["m"] = False
    assert await namespace_labels.hidden_names(auth, ORG, ["t", "team"]) == ["t"]
    assert sorted(gate.asked) == ["k", "m"]


async def test_an_org_wide_scope_under_an_audience_counts_a_name_withheld_for_its_label(
    gate: Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org-wide read leaves `t` out and counts it under `withheld.labelled_namespace`,
    as a read of `t` alone would, where the audience reads `t` and not `m` of its label."""

    async def nothing_restricted(org: str) -> list[str]:
        return []

    async def no_repositories(auth: Any, org: str) -> list[str]:
        return []

    async def no_collections(org: str, column: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    async def audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({"t", "u", "k", "team"})

    monkeypatch.setattr(context, "restricted_namespaces_hidden_from", nothing_restricted)
    monkeypatch.setattr(context, "repositories_hidden", no_repositories)
    monkeypatch.setattr(context, "collection_clause", no_collections)
    monkeypatch.setattr(reach, "audience_namespaces", audience_reads)
    set_current_auth(_token())
    gate.own["t"] = True
    gate.cut = {"m"}
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        scope = await context.every_namespace_scope(ORG)
        assert scope.accessible and scope.hidden == ("t",)
        assert reach.withheld_counts() == {"labelled_namespace": 1}


async def test_a_namespace_withheld_for_its_label_is_counted_and_an_audience_cut_is_not(
    gate: Gate,
) -> None:
    gate.cut = {"m"}
    with reach.bound(reach.Reach(org=ORG, audience=reach.Audience("group", "eng"))):
        with pytest.raises(namespace_labels.LabelWithheld):
            await namespace_labels.filter_reach(_token(), ORG, "t", Role.VIEWER)
        reach.note_withheld("team")
        assert reach.withheld_counts() == {"labelled_namespace": 1}
    assert reach.withheld_counts() == {}


async def test_unloaded_settings_refuse_with_a_retry(
    gate: Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(org: str) -> None:
        raise namespace_labels.LabelStateUnavailable()

    monkeypatch.setattr(namespace_labels, "_load", down)
    with pytest.raises(namespace_labels.LabelStateUnavailable) as refused:
        await namespace_labels.filter_reach(_token(), ORG, "t", Role.VIEWER)
    assert refused.value.status_code == 503


async def test_auth_off_admits_every_namespace(gate: Gate) -> None:
    gate.own = {}
    await namespace_labels.filter_reach(None, ORG, "t", Role.ADMIN)
    assert gate.asked == []
