"""A namespace administrator enrols a bot on a mirrored source and binds it to a group
audience, against a running server that requires sign-in: the dry run answers what the
binding admits and the hash its confirm sends, the confirm without it is refused, the
stored enrolment shows on inspect to the administrator alone, and clearing it needs no
preview. A bot the org does not hold is refused by name.

The conversation checks, the accountable person's checks, the rollout gate and the counts
over group evidence are `tests/unit/test_audience_admission_update.py`; a read under a
bound audience still admits no per-item copy."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import auth_on_sync
from tests.integration.fixtures.access import READER, Probe, leak_probe
from tests.integration.test_source_worker_turn_ch import HOME, HOST


def _signed_in(base: str) -> None:
    if not auth_on_sync(base):
        pytest.skip("an enrolment is a namespace administrator's own act under sign-in")


def _as_admin(probe: Probe, op: str, body: dict[str, Any]) -> httpx.Response:
    """`op` as the namespace's administrator, the subject that assigned the source."""
    token = probe.mint(org=probe.org, namespaces=[HOME], roles=["admin"], subject=HOST)
    return httpx.post(
        f"{probe.base}/v1/{op}",
        json={"org": probe.org, "namespace": HOME, **body},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )


async def _bot(org: str, name: str) -> None:
    from server.auth import machines
    from server.identity.app import account_admin

    bot = account_admin.bot_from(
        name=name,
        org=org,
        namespace_roles=[f"{HOME}=viewer"],
        public_key_pem=machines.generate_key()[1].decode(),
    )
    await account_admin.create_bot(bot, by="audience-admission-it", replace=False)


def _enrol(probe: Probe, bot: str, **body: Any) -> httpx.Response:
    binding = {"group": "group:eng", "host_enforced": True, "accountable": READER.email}
    enrolments = [{"bot": bot, "bindings": [binding]}]
    return _as_admin(
        probe,
        "knowledge.source.update",
        {"name": probe.source, "audience_admission": enrolments, **body},
    )


def _reason(answer: httpx.Response) -> str:
    body = answer.json()
    return str(body.get("reason") or (body.get("detail") or {}).get("reason") or "")


def _inspected(probe: Probe, token_roles: list[str]) -> Any:
    token = probe.mint(org=probe.org, namespaces=[HOME], roles=token_roles, subject=HOST)
    seen = httpx.post(
        f"{probe.base}/v1/knowledge.source.inspect",
        json={"org": probe.org, "namespace": HOME, "name": probe.source},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    assert seen.status_code == 200, seen.text[:300]
    return seen.json().get("audience_admission")


def test_a_binding_is_stored_after_its_dry_run_and_cleared_without_one(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a binding is stored without the hash of its dry run, when the dry run
    writes it, or when the stored enrolment is shown to a caller who is not the
    namespace's administrator."""
    _signed_in(control_plane_url)
    probe = leak_probe(control_plane_url, mint_test_token, ch_client, worker_source_org)
    bot = f"desk{uuid.uuid4().hex[:8]}"
    asyncio.run(_bot(probe.org, bot))

    preview = _enrol(probe, bot, dry_run=True)
    assert preview.status_code == 200, preview.text[:500]
    shown = preview.json()["audience_admission"]
    (binding,) = shown["bindings"]
    assert binding["bot"] == bot and binding["host_enforced"] is True
    # No group evidence holds group:eng, so the binding admits nothing yet.
    assert binding["items_admitted"] == 0 and "group_unresolved" in binding["warnings"]
    (cost,) = shown["bots"]
    assert cost["bot"] == bot and cost["write_cost"]
    assert _inspected(probe, ["admin"]) == []

    refused = _enrol(probe, bot)
    assert (refused.status_code, _reason(refused)) == (409, "preview_required"), refused.text
    stored = _enrol(probe, bot, preview_sha256=shown["preview_sha256"])
    assert stored.status_code == 200, stored.text[:500]
    assert stored.json()["audience_admission"]["enrolments"] == shown["enrolments"]
    assert _inspected(probe, ["admin"]) == shown["enrolments"]
    assert _inspected(probe, ["viewer"]) is None

    cleared = _as_admin(
        probe, "knowledge.source.update", {"name": probe.source, "audience_admission": []}
    )
    assert cleared.status_code == 200, cleared.text[:500]
    assert _inspected(probe, ["admin"]) == []


def test_a_bot_the_org_does_not_hold_is_refused_by_name(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    _signed_in(control_plane_url)
    probe = leak_probe(control_plane_url, mint_test_token, ch_client, worker_source_org)
    refused = _enrol(probe, f"none{uuid.uuid4().hex[:8]}", dry_run=True)
    assert (refused.status_code, _reason(refused)) == (422, "bot_unknown"), refused.text
    assert _inspected(probe, ["admin"]) == []
