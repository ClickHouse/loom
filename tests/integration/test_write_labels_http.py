"""A write's label over HTTP, on a server that enforces auth: a bot's `memory.set` or
`knowledge.upsert` that declares nothing after reading nothing is refused 422
`derivation_required` with nothing stored, and the same set declaring `labels: []` is
stored whole, its receipt naming the bot's writer rule; a declaration that names an access
mirror is refused, with no row stored. Skips on a server that does not enforce auth (an
auth-off server labels no write)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration.label_world import assert_derivation_required

MIRROR = "acl-0123456789abcdef01234567"


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    return httpx.post(f"{base}/v1/{op}", json=body, headers=headers, timeout=60)


class _Space:
    """A fresh org and namespace; each `bot()` is a new service account token, whose run
    has read nothing."""

    def __init__(self, base: str, mint: Any) -> None:
        self.base, self._mint = base, mint
        self.org, self.ns = unique_org("labels-http"), f"labels-{uuid.uuid4().hex[:6]}"
        unsigned = {"org": self.org, "namespace": self.ns, "memory_key": "k"}
        if httpx.post(f"{base}/v1/memory.get", json=unsigned, timeout=30).status_code != 401:
            pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")

    def bot(self) -> str:
        return str(self._mint(org=self.org, namespaces=[self.ns], roles=["writer"]))

    def post(self, op: str, body: dict[str, Any], token: str | None = None) -> httpx.Response:
        scope = {"org": self.org, "namespace": self.ns}
        return _post(self.base, token or self.bot(), op, {**scope, **body})


@pytest.fixture
def space(control_plane_url: str, mint_test_token: Any) -> _Space:
    return _Space(control_plane_url, mint_test_token)


def _receipt(ch_client: Any, org: str, key: str) -> dict[str, Any] | None:
    ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE loom.audit_log")
    rows = ch_client.query(
        "SELECT subject FROM loom.audit_log WHERE org = {org:String} AND event_type = 'memory.set'",
        parameters={"org": org},
    ).result_rows
    subjects = [json.loads(row[0]) for row in rows]
    return next((s for s in subjects if s.get("memory_key") == key), None)


def test_an_undeclared_bot_set_is_refused_and_its_declared_twin_stored(
    space: _Space, ch_client: Any
) -> None:
    value = f"The quarterly review moves to Thursday ({uuid.uuid4().hex[:8]})."
    row = {"agent": "a", "memory_key": "review/day"}
    assert_derivation_required(space.post("memory.set", {**row, "value": value}))
    assert space.post("memory.get", row).json()["found"] is False
    # `labels: []` declares content from outside Loom: stored whole, in the target.
    wrote = space.post("memory.set", {**row, "value": value, "labels": []})
    assert wrote.status_code == 200, wrote.text[:400]
    answer = wrote.json()
    assert (answer["label_checked"], answer["input_namespaces"]) == (True, [])
    assert "label_unchecked_reason" not in answer
    got = space.post("memory.get", row)
    assert (got.json()["found"], got.json()["value"]) == (True, value)
    receipt = wait_until(
        lambda: _receipt(ch_client, space.org, row["memory_key"]),
        description="the write's receipt",
    )
    assert receipt is not None
    assert (receipt["writer_rule"], receipt["writer_kind"]) == ("bot", "service_account")
    assert (receipt["label_checked"], receipt["declaration"]) == (True, "external")
    assert "label_unchecked_reason" not in receipt


@pytest.mark.parametrize("op", ["memory.set", "knowledge.upsert"])
def test_an_undeclared_bot_write_is_refused_stable_op_or_not(space: _Space, op: str) -> None:
    key = uuid.uuid4().hex[:8]
    body = (
        {"agent": "a", "memory_key": f"notes/{key}", "value": "Review notes."}
        if op == "memory.set"
        else {"source_uri": f"notes/{key}.md", "content": "Review notes."}
    )
    assert_derivation_required(space.post(op, body))


def test_a_declared_mirror_is_refused_and_nothing_is_stored(space: _Space, ch_client: Any) -> None:
    row = {"agent": "a", "memory_key": "mirrored/fact"}
    body = {**row, "value": "Copied from a mirrored source.", "labels": [MIRROR]}
    r = space.post("memory.set", body)
    assert r.status_code == 422, r.text[:400]
    detail = r.json()["detail"]
    assert (detail["reason"], detail["namespaces"]) == ("derived_from_mirror", [MIRROR])
    stored = ch_client.query(
        "SELECT count() FROM loom.memory WHERE org = {org:String} AND memory_key = {key:String}",
        parameters={"org": space.org, "key": row["memory_key"]},
    ).result_rows[0][0]
    assert stored == 0
    got = space.post("memory.get", row)
    assert got.status_code == 200 and got.json()["found"] is False, got.text[:400]
