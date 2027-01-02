"""An erasure's hold fields (`held_skipped`, `waiting_on_holds`) against a held document
its caller is not served: one in the derived shadow of a namespace the erasure names, and
one in the shadow of a namespace its label reach took a row of, each under a label set the
caller does not read.

Each case runs the same answer in two worlds that differ only by those documents' wait
rows. An erasure's held documents can sit in namespaces its scope does not name (a user's
erasure reaches every namespace, a namespace erasure's label reach takes rows of other
namespaces, a person erasure its mirrors and the namespaces its preview searched), so no
namespace's label state vouches for them before they are read. In an org that may hold a
labelled row, a caller with a principal is answered none of the counts, with
`hold_counts_withheld: true`, and the wait rows are not read; `holds_partial`, which the
scope and the caller's access decide, still answers. In an org with no labelled row, and
with auth off, the counts stay. CH-free."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, cast

import pytest

from server.auth import authz
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.core import label_scope, naming
from server.erasure.api.erasure import (
    ErasureListInput,
    ErasureRequestInput,
    ErasureRequestOutput,
    ErasureStatusInput,
    ScopeType,
)
from server.erasure.app import handlers, hold_waits, label_reach
from server.erasure.store import hold_waits as wait_store
from server.erasure.store import ledger as erasure_ledger
from server.knowledge.app import legal_holds
from server.knowledge.domain.legal_holds import HeldSet
from server.operations.base import Role

ORG = "acme"
ERASURE = "00000000-0000-0000-0000-0000000000e1"
ENDED = datetime(2000, 1, 1, 12, 0, 0)
ORG_ADMIN = AuthInfo(
    subject="ana@example.com",
    org=ORG,
    namespaces=("*",),
    roles=(Role.ORG_ADMIN,),
    is_service_account=False,
)
NS_ADMIN = AuthInfo(
    subject="ben@example.com",
    org=ORG,
    namespaces=("team", "ops"),
    roles=(Role.ADMIN,),
    is_service_account=False,
)
SPEAKER = json.dumps({"v": "speaker:fence", "decisions_reach": "scope", "namespaces": ["team"]})
SCOPES = [
    ("namespace", "team"),
    ("namespace_list", json.dumps(["ops", "team"])),
    ("speaker", SPEAKER),
    ("user_id", "u-7"),
]
SCOPE_IDS = [s for s, _ in SCOPES]


def _group(ns: str) -> dict[str, Any]:
    """One waiting document of `ns`, recorded under source `crm` and hold H-7."""
    return {
        "erasure_id": ERASURE,
        "namespace": ns,
        "state": "waiting",
        "source_name": "crm",
        "hold_ids": [7],
        "documents": 1,
        "turns": 0,
    }


def _waits(hidden: bool) -> list[dict[str, Any]]:
    """The erasure's wait rows: a document of `team` the caller reads, and in the hidden
    world a document of `team`'s shadow and one of `ops`'s shadow that its label reach
    took, each under a label set the caller does not read."""
    rows = [_group("team")]
    if hidden:
        rows += [_group(naming.shadow_of("team")), _group(naming.shadow_of("ops"))]
    return rows


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """The wait rows (`hidden` picks the world), the holds of every namespace, whether the
    org may hold a labelled row (`labelled`) and the reads made (`asked`). An org admin's
    view admits every namespace; a namespace admin administers `team` and `ops`."""
    state: dict[str, Any] = {"hidden": False, "labelled": True, "asked": []}

    async def hold_counts(org: str, ids: Any, **_: Any) -> list[dict[str, Any]]:
        state["asked"].append("hold_counts")
        return [{**r, "erasure_id": i} for r in _waits(state["hidden"]) for i in ids]

    async def held_otherwise(org: str, ids: Any, names: Any, **_: Any) -> list[Any]:
        state["asked"].append("waiting_rows_held_otherwise")
        return []

    async def held_set(org: str, ns: str) -> HeldSet:
        state["asked"].append("held_set")
        return HeldSet(sources={"crm": (7,)}, docs={})

    async def labelled(org: str) -> bool:
        return bool(state["labelled"])

    async def every_namespace_scope(org: str, **_: Any) -> Any:
        return auth_context.OrgScopeFilter(accessible=True, where="", params={})

    async def visible(names: Any, where: str, params: Any, **_: Any) -> set[str]:
        return set(names)

    async def row_reach(org: str, ns: str, role: Any) -> bool:
        auth = auth_context.current_auth()
        return auth is not None and ns in auth.namespaces

    monkeypatch.setattr(wait_store, "hold_counts", hold_counts)
    monkeypatch.setattr(wait_store, "waiting_rows_held_otherwise", held_otherwise)
    monkeypatch.setattr(wait_store, "visible_namespaces", visible)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(label_scope, "_labels_possible", labelled)
    monkeypatch.setattr(auth_context, "every_namespace_scope", every_namespace_scope)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    auth_context.set_current_auth(None)
    yield state
    auth_context.set_current_auth(None)


def _fields(world: dict[str, Any], scope_type: str, scope_value: str, hidden: bool) -> Any:
    world["hidden"] = hidden
    return hold_waits.hold_fields(ORG, [(ERASURE, scope_type, scope_value)])


@pytest.mark.parametrize("caller", [ORG_ADMIN, NS_ADMIN], ids=["org-admin", "ns-admin"])
@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_the_hold_fields_are_the_same_with_and_without_a_hidden_held_document(
    world: dict[str, Any], caller: AuthInfo, scope_type: str, scope_value: str
) -> None:
    """Fails when, in an org that may hold a labelled row, an erasure's hold fields for a
    caller with a principal count, list or are present for a held document of a shadow
    the caller does not read, or when the wait rows are read for them at all."""
    auth_context.set_current_auth(caller)
    plain = await _fields(world, scope_type, scope_value, hidden=False)
    hidden = await _fields(world, scope_type, scope_value, hidden=True)
    assert hidden == plain
    assert "hold_counts" not in world["asked"]
    if caller is NS_ADMIN and scope_type == "user_id":
        # A user's erasure names no namespace this admin administers: no hold field.
        assert hidden == {}
        return
    out = hidden[ERASURE]
    assert (out.held_skipped, out.waiting_on_holds) == (None, None)
    assert out.hold_counts_withheld is True
    # The scope and the caller's access decide it: a user's erasure reaches every
    # namespace of the org, which an org admin's view here admits whole.
    assert out.holds_partial is False


@pytest.mark.parametrize(("scope_type", "scope_value"), SCOPES, ids=SCOPE_IDS)
async def test_in_an_org_with_no_labelled_row_the_counts_stay(
    world: dict[str, Any], scope_type: str, scope_value: str
) -> None:
    """No row of such an org is hidden from any reader: an org admin is answered every
    document the erasure skipped, the shadows' and the label reach's included."""
    world["labelled"] = False
    auth_context.set_current_auth(ORG_ADMIN)
    out = (await _fields(world, scope_type, scope_value, hidden=True))[ERASURE]
    assert (out.held_skipped, out.hold_counts_withheld) == (3, None)
    assert out.waiting_on_holds == [
        {"hold_id": "H-7", "namespace": "ops", "documents": 1, "turns": 0},
        {"hold_id": "H-7", "namespace": "team", "documents": 2, "turns": 0},
    ]


async def test_with_auth_off_the_counts_stay(world: dict[str, Any]) -> None:
    """A request with no caller has no reader to hide a row from, in any org."""
    out = (await _fields(world, "namespace", "team", hidden=True))[ERASURE]
    assert (out.held_skipped, out.hold_counts_withheld) == (3, None)


# ---- the answers that carry them ----


def _ledger_row(scope_type: str, scope_value: str) -> dict[str, Any]:
    """A completed erasure's ledger row: the same in both worlds."""
    return {
        "id": ERASURE,
        "org": ORG,
        "scope_type": scope_type,
        "scope_value": scope_value,
        "requester": "human:ana@example.com",
        "status": "completed",
        "current_step": 14,
        "requested_at": ENDED,
        "completed_at": ENDED,
        "failure_reason": "",
        "residue_count": 0,
        "residue": "{}",
        "verified_at": ENDED,
        "census": json.dumps({"loom.memory": 0}),
        "detail": "",
        "steps_completed": ["memory.delete"],
        "steps_completed_count": 1,
        "reversals_count": 0,
        "mirror_marked": False,
    }


# The scopes whose answers these build without a person receipt's reads.
ANSWERED = [s for s in SCOPES if s[0] != "speaker"]
ANSWERED_IDS = [s for s, _ in ANSWERED]


@pytest.fixture
def answers(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    async def none_left(*_: Any, **__: Any) -> tuple[list[Any], bool]:
        return [], False

    async def readable(row: Any, detail: Any) -> bool:
        return True

    async def scope(org: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    monkeypatch.setattr(handlers, "_sources_left", none_left)
    monkeypatch.setattr(handlers, "written_left", none_left)
    monkeypatch.setattr(handlers, "_authorize_status_read", readable)
    monkeypatch.setattr(handlers, "_list_scope", scope)
    return world


async def _status(world: dict[str, Any], hidden: bool) -> Any:
    world["hidden"] = hidden
    return await handlers.handle_erasure_status(ErasureStatusInput(erasure_id=ERASURE))


async def _list(world: dict[str, Any], hidden: bool) -> Any:
    world["hidden"] = hidden
    return await handlers.handle_erasure_list(ErasureListInput(org=ORG))


def _request_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def admin(*_: Any, **__: Any) -> bool:
        return True

    async def no_plan(*_: Any, **__: Any) -> str:
        return ""

    @asynccontextmanager
    async def no_session() -> Any:
        yield

    async def begin(input: ErasureRequestInput, **_: Any) -> Any:
        return input, {"mirror_marked": False, "scope_type": input.scope_type}, ERASURE, ENDED

    async def run(input: Any, row: Any, erasure_id: str, now: Any, **_: Any) -> Any:
        return ErasureRequestOutput.model_validate(
            {
                "erasure_id": erasure_id,
                "status": "completed",
                "steps": [{"step": "memory.delete", "rows_affected": 0}],
                "requested_at": ENDED,
                "completed_at": ENDED,
                "verified_at": ENDED,
            }
        )

    monkeypatch.setattr(handlers, "_admin_of_scope_namespace", admin)
    monkeypatch.setattr(hold_waits, "require_holds_rollout", nothing)
    monkeypatch.setattr(label_reach, "plan_detail", no_plan)
    monkeypatch.setattr(handlers, "saga_session", no_session)
    monkeypatch.setattr(handlers, "begin_erasure", begin)
    monkeypatch.setattr(handlers, "_run_recorded", run)


@pytest.mark.parametrize("caller", [ORG_ADMIN, NS_ADMIN], ids=["org-admin", "ns-admin"])
@pytest.mark.parametrize(("scope_type", "scope_value"), ANSWERED, ids=ANSWERED_IDS)
async def test_the_status_and_the_request_are_the_same_with_and_without_a_hidden_held_document(
    answers: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caller: AuthInfo,
    scope_type: str,
    scope_value: str,
) -> None:
    """Fails when `erasure.status` or `erasure.request`, answered to an admin in an org
    that may hold a labelled row, counts or names a held document the admin is not served,
    or answers without saying the counts are withheld."""

    async def fetch(erasure_id: str) -> dict[str, Any]:
        return _ledger_row(scope_type, scope_value)

    monkeypatch.setattr(erasure_ledger, "fetch_request_status", fetch)
    _request_stubs(monkeypatch)
    auth_context.set_current_auth(caller)
    # A user's erasure names no namespace a namespace admin administers: no hold field.
    answered = caller is ORG_ADMIN or scope_type != "user_id"
    plain = await _status(answers, hidden=False)
    hidden = await _status(answers, hidden=True)
    assert hidden.model_dump(mode="json") == plain.model_dump(mode="json")
    body = hidden.model_dump(mode="json")
    assert body.get("hold_counts_withheld") is (True if answered else None)
    assert "held_skipped" not in body and "waiting_on_holds" not in body

    request = ErasureRequestInput(
        org=ORG, scope_type=cast(ScopeType, scope_type), scope_value=scope_value, requester="r"
    )
    answers["hidden"] = False
    plain_request = (await handlers.handle_erasure_request(request)).model_dump(mode="json")
    answers["hidden"] = True
    hidden_request = (await handlers.handle_erasure_request(request)).model_dump(mode="json")
    assert hidden_request == plain_request
    assert hidden_request.get("hold_counts_withheld") is (True if answered else None)
    assert "held_skipped" not in hidden_request
    assert "hold_counts" not in answers["asked"]

    # With auth off the same erasure answers every document a hold kept.
    auth_context.set_current_auth(None)
    kept = (await handlers.handle_erasure_request(request)).model_dump(mode="json")
    assert (kept["held_skipped"], kept.get("hold_counts_withheld")) == (3, None)


async def test_the_list_is_the_same_with_and_without_a_hidden_held_document(
    answers: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an `erasure.list` row, read by an org admin in an org that may hold a
    labelled row, counts or names a held document the admin is not served."""

    async def page(org: str, **_: Any) -> list[dict[str, Any]]:
        return [_ledger_row(t, v) for t, v in ANSWERED]

    monkeypatch.setattr(erasure_ledger, "list_requests", page)
    auth_context.set_current_auth(ORG_ADMIN)
    plain = await _list(answers, hidden=False)
    hidden = await _list(answers, hidden=True)
    assert hidden.model_dump(mode="json") == plain.model_dump(mode="json")
    rows = hidden.model_dump(mode="json")["rows"]
    assert {r["hold_counts_withheld"] for r in rows} == {True}
    assert not any("held_skipped" in r or "waiting_on_holds" in r for r in rows)
    assert "hold_counts" not in answers["asked"]
