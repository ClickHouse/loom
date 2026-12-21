# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""What the dashboard's Live tab and `loom live source` show of a live source's checklist,
against real ClickHouse users on the test's own server, through the real HTTP router in
this process: a write grant is named and nothing is registered, then the same source,
fixed, registers and serves once its spec is approved; and an external ClickHouse is
registered once its host is listed and its user fixed, keeps serving through a failed
rotation, and is refused on the next check pass after a write grant comes back."""

from __future__ import annotations

import argparse
import json
from typing import Any

import pytest
from loom import cli_live

from server.live.api.models_sources import (
    LiveSourceListOutput,
    LiveSourceRow,
    LiveSourceSetSpecOutput,
)
from tests.integration import _live_targets
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    head,
    live_targets,
    post,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org
from tests.integration.test_live_egress_hosts import _mode
from tests.integration.test_live_probes import _ops, _pass, _probe_only
from tests.integration.test_live_registration_ready import _OPS, _errors, _spec

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

NS, NAME = "analytics", "events"
_WINDOW = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T12:00:00Z"}
_CALL = {"op": f"{NS}/{NAME}/errors_by_service", "params": _WINDOW}


def _writer(targets: LiveTargets, label: str) -> dict[str, Any]:
    """A user that reads the error events and the view the spec names, and may write to
    the events table: the owner's mistake."""
    _errors(targets)
    user = targets.user(
        label,
        grants=[
            "GRANT SELECT ON {db}.errors TO {user}",
            "GRANT SELECT ON {db}.recent_errors TO {user}",
            "GRANT INSERT ON {db}.events TO {user}",
        ],
    )
    user["objects"] = [*user["objects"], f"{targets.database}.errors"]
    return user


def _revoke_insert(targets: LiveTargets, user: dict[str, Any]) -> None:
    targets.ch.command(f"REVOKE INSERT ON {targets.database}.events FROM {user['login']}")


def _failed(answer: Any) -> list[dict[str, Any]]:
    return [c for c in answer.json()["detail"]["checks"] if not c["ok"]]


async def _rows(served: Any, admin: str, org: str) -> list[LiveSourceRow]:
    listed = await post(served, admin, "live.source.list", {"org": org, "namespace": NS})
    assert listed.status_code == 200, listed.text[:800]
    return LiveSourceListOutput.model_validate(listed.json()).sources


async def _set_and_approve(served: Any, admin: str, org: str, targets: LiveTargets) -> str:
    where = {"org": org, "namespace": NS, "name": NAME}
    set_ = await post(served, admin, "live.source.set_spec", {**where, "spec": _spec(targets)})
    assert set_.status_code == 200, set_.text[:800]
    digest = LiveSourceSetSpecOutput.model_validate(set_.json()).digest
    approved = await post(served, admin, "live.source.approve", {**where, "digest": digest})
    assert approved.status_code == 200, approved.text[:800]
    assert LiveSourceRow.model_validate(approved.json()).serving == "ready"
    return digest


async def _query(served: Any, bearer: str, org: str) -> tuple[str, str | None]:
    answered = await post(served, bearer, "live.query", {"org": org, "calls": [_CALL]})
    assert answered.status_code == 200, answered.text[:800]
    [call] = answered.json()["calls"]
    return call["status"], call.get("reason")


async def test_a_write_grant_is_named_and_nothing_is_registered(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    user = _writer(live_targets, "live_tab_write")
    org = unique_org("live-tab")
    admin = token(mint_test_token, org, NS, "admin")
    body = {"org": org, "namespace": NS, "name": NAME, **user}

    refused = await post(served, admin, "live.source.add", body)
    assert refused.status_code == 422, refused.text[:800]
    assert refused.json()["detail"]["reason"] == "checklist"
    [grants] = _failed(refused)
    assert grants["code"] == "grants"
    assert await _rows(served, admin, org) == []
    # The command prints the same item, in the server's sentence.
    printed = cli_live.failed_lines(refused.json()["detail"]["checks"])
    assert printed[0] == f"  failed: {grants['item']}: {grants['sentence']}"

    _revoke_insert(live_targets, user)
    added = await post(served, admin, "live.source.add", body)
    assert added.status_code == 200, added.text[:800]
    assert LiveSourceRow.model_validate(added.json()).serving == "pending"

    digest = await _set_and_approve(served, admin, org, live_targets)
    [row] = await _rows(served, admin, org)
    assert (row.serving, row.active_spec, row.pending) == ("ready", digest, None)
    assert row.breaker == "closed" and row.org_cap and row.org_cap > 0
    listed = {"sources": [row.model_dump(mode="json")]}
    [line] = cli_live.list_lines(argparse.Namespace(), NS, listed)[:1]
    assert line.startswith(f"{NAME}  clickhouse  ready  last passing check ")
    assert user["credential"] not in json.dumps(listed)


async def test_an_external_clickhouse_is_registered_rotated_and_refused_after_a_new_grant(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import hosts
    from server.core.ch import own_write_reads
    from server.live.app import egress_hosts, registrations
    from server.live.store import sources
    from server.live.workers import checks as check_pass

    host = _live_targets.host()
    # The target listens on loopback, which the egress check never refuses: here it reads
    # as an external host, and as no endpoint setting's host.
    loopback = hosts.is_loopback_host
    monkeypatch.setattr(hosts, "is_loopback_host", lambda h: h != host and loopback(h))
    monkeypatch.setattr(hosts, "configured_hosts", lambda: frozenset())
    monkeypatch.setattr(hosts, "_observers", [])
    monkeypatch.setattr(hosts, "_approved", {})
    monkeypatch.setattr(egress_hosts, "_read", True)
    # The registrations a check pass takes, before the probe pass below stubs them out.
    due = sources.due_for_check
    org = unique_org("live-journey")
    admin = token(mint_test_token, org, NS, "admin")
    user = _writer(live_targets, "live_journey")
    body = {"org": org, "namespace": NS, "name": NAME, **user}
    try:
        # 1. Egress rule: an unlisted host is refused before anything is stored.
        _mode(monkeypatch, "enforce", "api.example.com")
        unlisted = await post(served, admin, "live.source.add", body)
        assert unlisted.status_code == 422, unlisted.text[:800]
        assert "host" in {c["code"] for c in _failed(unlisted)}
        assert await _rows(served, admin, org) == []
        _mode(monkeypatch, "enforce", f"api.example.com,{host}")

        # 2 and 3. The owner's write grant is named and nothing is registered; once it is
        # revoked the source registers pending, its password sealed.
        written = await post(served, admin, "live.source.add", body)
        assert written.status_code == 422, written.text[:800]
        assert [c["code"] for c in _failed(written)] == ["grants"]
        assert await _rows(served, admin, org) == []
        _revoke_insert(live_targets, user)
        added = await post(served, admin, "live.source.add", body)
        assert added.status_code == 200, added.text[:800]
        assert LiveSourceRow.model_validate(added.json()).serving == "pending"
        stored = await head(org, NS, NAME)
        assert stored is not None and stored["credential_enc"]
        assert user["credential"] not in str(stored["credential_enc"])

        # 4. Spec, approval and one probe pass: every operation probes ok.
        await _set_and_approve(served, admin, org, live_targets)
        _probe_only(monkeypatch, org)
        out = await _pass()
        assert (out["probed"], out["probe_failing"]) == (len(_OPS), 0)
        assert {state for state, _ in (await _ops(served, admin, org)).values()} == {"ok"}
        [row] = await _rows(served, admin, org)
        assert row.serving == "ready"

        # 5. A rotation the target refuses keeps the old password serving.
        where = {"org": org, "namespace": NS, "name": NAME}
        wrong = await post(served, admin, "live.source.rotate", {**where, "credential": "x" * 24})
        assert wrong.status_code == 422, wrong.text[:800]
        assert wrong.json()["detail"]["reason"] == "checklist"
        assert "login" in {c["code"] for c in _failed(wrong)}
        assert await _query(served, admin, org) == ("ok", None)
        new = f"pw-{live_targets.suffix}-rotated"
        live_targets.ch.command(f"ALTER USER {user['login']} IDENTIFIED BY '{new}'")
        rotated = await post(served, admin, "live.source.rotate", {**where, "credential": new})
        assert rotated.status_code == 200, rotated.text[:800]
        assert LiveSourceRow.model_validate(rotated.json()).serving == "ready"

        # The write grant comes back: the next check pass refuses the source, and its calls
        # read unavailable.
        live_targets.ch.command(
            f"GRANT INSERT ON {live_targets.database}.events TO {user['login']}"
        )
        row_now = await head(org, NS, NAME)
        assert row_now is not None
        await sources.insert(
            row_now
            | {
                "version": int(row_now["version"]) + 1,
                "checked_at": row_now["checked_at"].replace(year=2000),
            }
        )
        registrations.invalidate(org, NS, NAME)

        async def only_this_org(*args: Any, **kw: Any) -> list[dict[str, Any]]:
            return [r for r in await due(*args, **kw) if r["org"] == org]

        monkeypatch.setattr(sources, "due_for_check", only_this_org)
        with own_write_reads():
            checked = await check_pass.run_pass()
        assert (checked["checked"], checked["refused"]) == (1, 1)
        registrations.invalidate(org, NS, NAME)
        [row] = await _rows(served, admin, org)
        assert row.serving == "refused"
        assert await _query(served, admin, org) == ("unavailable", "registration_refused")
    finally:
        hosts._allow_cache.clear()
