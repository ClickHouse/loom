"""The gate refuses a namespace with a default label to every caller until the setting is
cleared (docs/architecture/labels.md). A writer whose token names it, an org admin and a
platform admin are each refused it on memory.get, memory.search, memory.list,
knowledge.search and knowledge.get in the words of a name their claim does not cover: the
answer a token of the same subject that names only another namespace gets for a name that
does not exist. memory.get_by_id answers its row as an id that never existed;
namespace.list_mine and a search across the caller's namespaces leave it out. With auth
off the gate refuses it as a namespace it cannot access.

The setting is written in this process (`namespace_labels.put_settings`, which moves the
org's watermark): no op sets one yet. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from typing import Any

import httpx
import pytest

from server.auth import authz, namespace_labels
from server.operations.base import Role
from tests.integration import _in_process
from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import unique_org

# The reads probed, each with the body that names one namespace.
_READS = ("memory.get", "memory.search", "memory.list", "knowledge.search", "knowledge.get")
_KEY = "note"
_URI = "kb://note.md"


@dataclass(frozen=True)
class _Seed:
    org: str
    hidden: str
    absent: str
    visible: str
    word: str
    memory_id: str


def _call(base: str, token: str | None, op: str, body: dict[str, Any]) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(base_url=base, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=body, headers=headers)


def _ok(base: str, token: str | None, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _signs_in(base: str) -> bool:
    """Whether the server refuses a call that carries no bearer."""
    return _call(base, None, "namespace.list_mine", {}).status_code == 401


def _body(seed: _Seed, op: str, namespace: str) -> dict[str, Any]:
    where = {"org": seed.org, "namespace": namespace}
    return {
        "memory.get": {**where, "agent": "a", "memory_key": _KEY},
        "memory.search": {**where, "agent": "a", "query": seed.word},
        "memory.list": {**where, "agent": "a"},
        "knowledge.search": {**where, "query": seed.word},
        "knowledge.get": {**where, "source_uri": _URI},
    }[op]


def _seed(base: str, token: str | None, org: str) -> _Seed:
    """A memory and a document in the hidden namespace, each naming a fresh word."""
    tag = uuid.uuid4().hex[:8]
    word = f"quillon{tag}"
    seed = _Seed(org, f"hidden-{tag}", f"absent-{tag}", f"open-{tag}", word, "")
    where = {"org": org, "namespace": seed.hidden}
    written = _ok(
        base,
        token,
        "memory.set",
        {**where, "agent": "a", "memory_key": _KEY, "value": f"The {word} plan stays here."},
    )
    _ok(base, token, "knowledge.add", {**where, "source_uri": _URI, "content": f"The {word} plan."})
    return replace(seed, memory_id=str(written["memory_id"]))


def _label(org: str, namespace: str, default_label: list[str]) -> None:
    """Write the namespace's default label, then wait until every server process has
    heard of it (the watermark the write moved)."""

    async def put() -> None:
        await namespace_labels.put_settings(
            org, namespace, set_by="it-suite", default_label=default_label
        )

    _in_process.run(put)
    acl_change_adopted()


def _same_refusal(hidden: httpx.Response, absent: httpx.Response, seed: _Seed) -> None:
    """`hidden` answers as `absent` does, with the names swapped."""
    assert hidden.status_code == absent.status_code, (hidden.text[:300], absent.text[:300])
    assert seed.word not in hidden.text, hidden.text[:300]
    if hidden.status_code != 403:
        return
    got, want = hidden.json()["detail"], absent.json()["detail"]
    assert got["code"] == want["code"] == "AUTH_INSUFFICIENT", hidden.text[:300]
    assert got["message"].replace(seed.hidden, seed.absent) == want["message"], hidden.text[:300]


def _missing_by_id(base: str, token: str, seed: _Seed) -> None:
    """The hidden row's id answers as an id that never existed."""
    held = _call(base, token, "memory.get_by_id", {"org": seed.org, "memory_id": seed.memory_id})
    never = _call(
        base, token, "memory.get_by_id", {"org": seed.org, "memory_id": str(uuid.uuid4())}
    )
    assert held.status_code == never.status_code, (held.text[:300], never.text[:300])
    assert seed.word not in held.text, held.text[:300]
    if held.status_code == 200:
        assert held.json()["found"] is False and never.json()["found"] is False


def _listed(base: str, token: str, seed: _Seed) -> set[str]:
    out = _ok(base, token, "namespace.list_mine", {"org": seed.org})
    return {r["namespace"] for r in out["rows"]} | {
        e["namespace"] for e in out["completes_registration"]
    }


def _searched_across(base: str, token: str, seed: _Seed) -> str:
    """A memory search from the open namespace across every namespace the token reads."""
    body = {**_body(seed, "memory.search", seed.visible), "namespace_scope": "all_mine"}
    r = _call(base, token, "memory.search", body)
    assert r.status_code == 200, r.text[:300]
    return r.text


@pytest.mark.slow
def test_a_namespace_with_a_default_label_is_refused_until_cleared(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    base = control_plane_url
    if not _signs_in(base):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org = unique_org("default-label")
    seeder = mint_test_token(org=org, namespaces=["*"], roles=["writer"], subject="seeder")
    seed = _seed(base, seeder, org)
    writer = mint_test_token(
        org=org, namespaces=[seed.hidden, seed.visible], roles=["writer"], subject="writer"
    )
    org_admin = mint_test_token(
        org=org, namespaces=["*"], roles=["org_admin"], subject="boss", is_service_account=False
    )
    operator = mint_test_token(
        org="*", namespaces=["*"], roles=["platform_admin"], subject="operator"
    )
    # Each caller's answer for a name its claim does not cover: a writer token of the same
    # subject, naming only the open namespace.
    callers = {
        "writer": (writer, writer),
        "org admin": (
            org_admin,
            mint_test_token(
                org=org,
                namespaces=[seed.visible],
                roles=["writer"],
                subject="boss",
                is_service_account=False,
            ),
        ),
        "platform admin": (
            operator,
            mint_test_token(
                org=org, namespaces=[seed.visible], roles=["writer"], subject="operator"
            ),
        ),
    }
    # Each caller reads it before the setting, and the writer finds it in its lists.
    for who, (token, _) in callers.items():
        got = _ok(base, token, "memory.get", _body(seed, "memory.get", seed.hidden))
        assert got["found"] is True, who
    assert seed.hidden in _listed(base, writer, seed)
    wait_until(
        lambda: seed.word in _searched_across(base, writer, seed),
        max_wait=60,
        interval=1.0,
        description="the hidden memory in a search across the writer's namespaces",
    )

    _label(org, seed.hidden, ["k"])
    for who, (token, reference) in callers.items():
        for op in _READS:
            hidden = _call(base, token, op, _body(seed, op, seed.hidden))
            absent = _call(base, reference, op, _body(seed, op, seed.absent))
            try:
                _same_refusal(hidden, absent, seed)
            except AssertionError as e:
                raise AssertionError(f"{who}, {op}: {e}") from e
        _missing_by_id(base, token, seed)
    write = _call(
        base, writer, "memory.set", {**_body(seed, "memory.get", seed.hidden), "value": "x"}
    )
    assert write.status_code == 403, write.text[:300]
    assert seed.hidden not in _listed(base, writer, seed)
    assert seed.word not in _searched_across(base, writer, seed)

    _label(org, seed.hidden, [])
    got = _ok(base, writer, "memory.get", _body(seed, "memory.get", seed.hidden))
    assert got["found"] is True and seed.word in str(got["value"])
    assert seed.hidden in _listed(base, writer, seed)


@pytest.mark.slow
def test_with_auth_off_the_namespace_cannot_be_accessed(
    control_plane_url: str, ch_client: Any
) -> None:
    base = control_plane_url
    if _signs_in(base):
        pytest.skip("needs a server that does not require sign-in")
    org = unique_org("default-label-open")
    seed = _seed(base, None, org)
    _label(org, seed.hidden, ["k"])
    for op in _READS:
        r = _call(base, None, op, _body(seed, op, seed.hidden))
        assert r.status_code == 403, f"{op}: {r.text[:300]}"
        detail = r.json()["detail"]
        assert detail["code"] == "AUTH_INSUFFICIENT", f"{op}: {r.text[:300]}"
        assert authz._missing_words(None, Role.VIEWER, org, seed.hidden) in detail["message"]
        assert seed.word not in r.text, f"{op}: {r.text[:300]}"
    held = _call(base, None, "memory.get_by_id", {"org": org, "memory_id": seed.memory_id})
    assert held.status_code in (200, 403, 404), held.text[:300]
    assert seed.word not in held.text, held.text[:300]
    _label(org, seed.hidden, [])
    got = _ok(base, None, "memory.get", _body(seed, "memory.get", seed.hidden))
    assert got["found"] is True
