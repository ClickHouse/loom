"""A document source's environment tier against the deployment's, on the test's own
ClickHouse, through the real HTTP transport in this process on a server that requires a
token, the deployment's tier set by `deployment_tier`: an add of another tier needs a
namespace admin's override reason, whose audit row holds its digest; an update to another
tier stops the source's sync turns, list and inspect show why, and the deployment's tier
changed to the source's clears it at the next turn with no rewrite; an override binds to
its pair of tiers; `loom knowledge source add` says how to add a source of another tier;
and an assigned worker source held for its tier starts no turn and loses the turn it had."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from server.core.hashing import sha256_value
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._resources import (
    grant_row,
    grant_rows,
    past_rate_limit,
    seed_namespaces,
    unique_org,
)
from tests.integration._source_states import stored_detail
from tests.integration._sources import NAME, retirement, seed_source
from tests.unit.notion_fake import PageStore

REASON = "Shared test fixture for the release checks."
OWNER = "owner@example.com"
# The page a source names; each case adds it in an org of its own.
PAGE = str(uuid.uuid4())
# The audit rows of an add may land after its answer.
_LANDED_S = 25.0


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """`_in_process.served`, with a source's upstream probe answering, as for a source
    whose items its credential reads, and the page store answered by a fake, which an
    add's acknowledgement reads what the source exposes from."""
    from server.clients import notion
    from server.knowledge.app import source_probes

    monkeypatch.setattr(
        source_probes, "probe", AsyncMock(return_value=source_probes.Probe(documents=0, items=[]))
    )
    pages = httpx.AsyncClient(transport=httpx.MockTransport(PageStore().answer))
    monkeypatch.setattr(notion, "get_client", lambda: pages)
    try:
        async with _in_process.served(monkeypatch) as client:
            yield client
    finally:
        await pages.aclose()


@pytest.fixture
def deployment_tier(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Sets this process's deployment tier, as `LOOM_ENVIRONMENT_TIER` does."""
    from server.settings import settings

    def set_to(tier: str) -> None:
        monkeypatch.setattr(settings, "environment_tier", tier)

    return set_to


def _scope(ch_client: Any, label: str) -> tuple[str, str]:
    """A fresh org and its one registered namespace."""
    org, ns = unique_org(label), f"decks-{uuid.uuid4().hex[:6]}"
    seed_namespaces(ch_client, [{"org": org, "namespace": ns, "owner_email": OWNER}])
    return org, ns


def _person(mint: Any, org: str, ns: str, roles: list[str], subject: str) -> str:
    return str(
        mint(org=org, namespaces=[ns], roles=roles, subject=subject, is_service_account=False)
    )


async def _post(client: httpx.AsyncClient, token: str, op: str, body: dict[str, Any]) -> Any:
    return await past_rate_limit(
        lambda: client.post(
            f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60.0
        )
    )


def _add(org: str, ns: str, **tier: str) -> dict[str, Any]:
    """An add of a page source holding its own credential, with the `tier` fields."""
    return {
        "org": org,
        "namespace": ns,
        "name": NAME,
        "kind": "notion",
        "items": [{"type": "page", "id": PAGE}],
        "credential": "read-only-source-credential",
        **tier,
    }


async def _acknowledged(
    client: httpx.AsyncClient, token: str, body: dict[str, Any]
) -> dict[str, Any]:
    """The add `body` naming its permission path: the person's acknowledgement of what the
    source exposes, the hash its dry run answers."""
    shown = await _post(client, token, "knowledge.source.add", {**body, "dry_run": True})
    assert shown.status_code == 200, shown.text[:300]
    return {**body, "collection_wide_ack": shown.json()["ack_hash"]}


async def _answers(
    client: httpx.AsyncClient, token: str, org: str, ns: str
) -> list[dict[str, Any]]:
    """The source as `knowledge.source.list` and `knowledge.source.inspect` answer it."""
    listed = await _post(client, token, "knowledge.source.list", {"org": org, "namespace": ns})
    assert listed.status_code == 200, listed.text[:300]
    (entry,) = [s for s in listed.json()["sources"] if s["name"] == NAME]
    named = {"org": org, "namespace": ns, "name": NAME}
    inspected = await _post(client, token, "knowledge.source.inspect", named)
    assert inspected.status_code == 200, inspected.text[:300]
    return [entry, inspected.json()]


def _subject(row: dict[str, Any]) -> dict[str, Any]:
    subject = row["subject"]
    return dict(subject if isinstance(subject, dict) else json.loads(subject))


async def _override_row(client: httpx.AsyncClient, token: str, org: str, ns: str) -> dict[str, Any]:
    """The one `knowledge.source.add` audit row of the namespace that records an
    override."""

    async def landed() -> list[dict[str, Any]]:
        body = {"org": org, "namespace": ns, "event_type": "knowledge.source.add", "limit": 50}
        r = await _post(client, token, "audit.list", body)
        assert r.status_code == 200, r.text[:300]
        return [row for row in r.json()["rows"] if "tier_override" in _subject(row)]

    (row,) = await eventually(landed, max_wait=_LANDED_S, description="the add's override row")
    return row


def _digest_only(row: dict[str, Any], tier: str, deployment: str, reason: str) -> None:
    """`row`'s override names the pair of tiers and holds the reason as a digest alone."""
    granted = _subject(row)["tier_override"]
    assert (granted["tier"], granted["deployment_tier"]) == (tier, deployment), granted
    assert granted["reason"] == {"sha256": sha256_value(reason), "chars": len(reason)}
    assert reason not in json.dumps(row)


async def test_an_add_of_another_tier_needs_an_admins_reason_and_audits_its_digest(
    served: httpx.AsyncClient,
    deployment_tier: Callable[[str], None],
    mint_test_token: Any,
    ch_client: Any,
) -> None:
    """Fails when an add of another tier than the deployment's is stored without a
    reason or with a writer's, when the refusal does not name both tiers, or when the
    admitted add's audit row holds the reason's text rather than its digest."""
    deployment_tier("staging")
    org, ns = _scope(ch_client, "tier-add")
    admin = _person(mint_test_token, org, ns, ["admin", "writer"], "ana@example.com")
    writer = _person(mint_test_token, org, ns, ["writer"], "wes@example.com")

    refused = await _post(served, admin, "knowledge.source.add", _add(org, ns, tier="production"))
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["reason"], detail["tier"], detail["deployment_tier"]) == (
        "tier_mismatch",
        "production",
        "staging",
    )
    assert "'production'" in detail["message"] and "'staging'" in detail["message"]

    with_reason = _add(org, ns, tier="production", tier_override_reason=REASON)
    by_writer = await _post(served, writer, "knowledge.source.add", with_reason)
    assert by_writer.status_code == 403, by_writer.text[:300]
    assert by_writer.json()["detail"]["reason"] == "admin_required"
    assert retirement(ch_client, org, ns) == []

    acknowledged = await _acknowledged(served, admin, with_reason)
    added = await _post(served, admin, "knowledge.source.add", acknowledged)
    assert added.status_code == 200, added.text[:300]
    check = added.json()["tier_check"]
    assert (check["state"], check["override"]["reason"]) == ("override", REASON), check
    _digest_only(await _override_row(served, admin, org, ns), "production", "staging", REASON)


async def test_an_update_to_another_tier_stops_the_sync_until_the_deployments_tier_matches(
    served: httpx.AsyncClient,
    deployment_tier: Callable[[str], None],
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source updated to another tier than the deployment's still turns,
    when list or inspect does not show the stopped sync and the check to an admin and a
    viewer alike, or when the deployment's tier changed to the source's leaves it stopped
    or rewrites the source's row."""
    from server.knowledge.app import source_sync

    deployment_tier("staging")
    org, ns = _scope(ch_client, "tier-update")
    seed_source(ch_client, org, ns)
    admin = _person(mint_test_token, org, ns, ["admin", "writer"], "ana@example.com")
    viewer = _person(mint_test_token, org, ns, ["viewer"], "vera@example.com")
    turned: list[str] = []

    async def turn(src: Any, state: Any, run: Any) -> source_sync.TurnResult:
        turned.append(src.name)
        return source_sync.TurnResult()

    monkeypatch.setattr(source_sync, "_turn_of", lambda src: turn)
    named = {"org": org, "namespace": ns, "name": NAME}

    updated = await _post(served, admin, "knowledge.source.update", {**named, "tier": "production"})
    assert updated.status_code == 200, updated.text[:300]
    assert updated.json()["tier_check"]["state"] == "mismatch"
    passed = await source_sync.run_sync(org=org, namespace=ns, only=NAME, full=True)
    assert turned == [] and not [e for e in passed.errors if org in e], passed.errors
    detail = stored_detail(ch_client, org, ns, NAME)
    assert (detail["status"], detail["blocked"]) == ("blocked", ["tier_mismatch"]), detail
    for token in (admin, viewer):
        for answer in await _answers(served, token, org, ns):
            sync, check = answer["sync"], answer["tier_check"]
            assert (sync["status"], sync["reason"]) == ("blocked", "tier_mismatch"), answer
            assert (check["state"], check["tier"], check["deployment_tier"]) == (
                "mismatch",
                "production",
                "staging",
            )
    version = retirement(ch_client, org, ns, columns="version")

    deployment_tier("production")
    await source_sync.run_sync(org=org, namespace=ns, only=NAME, full=True)
    assert turned == [NAME]
    detail = stored_detail(ch_client, org, ns, NAME)
    assert detail["status"] == "ok" and "blocked" not in detail, detail
    for answer in await _answers(served, viewer, org, ns):
        assert (answer["sync"]["status"], answer["tier_check"]["state"]) == ("ok", "match")
    assert retirement(ch_client, org, ns, columns="version") == version


async def test_an_override_binds_to_the_deployment_tier_it_was_given_for(
    served: httpx.AsyncClient,
    deployment_tier: Callable[[str], None],
    mint_test_token: Any,
    ch_client: Any,
) -> None:
    """Fails when an override recorded on a staging deployment lets the source sync on a
    development one, or when a viewer is shown its reason rather than who gave it and
    when."""
    deployment_tier("staging")
    org, ns = _scope(ch_client, "tier-pair")
    admin = _person(mint_test_token, org, ns, ["admin", "writer"], "ana@example.com")
    viewer = _person(mint_test_token, org, ns, ["viewer"], "vera@example.com")
    with_reason = _add(org, ns, tier="production", tier_override_reason=REASON)
    acknowledged = await _acknowledged(served, admin, with_reason)
    added = await _post(served, admin, "knowledge.source.add", acknowledged)
    assert added.status_code == 200, added.text[:300]

    for answer in await _answers(served, viewer, org, ns):
        check = answer["tier_check"]
        assert check["state"] == "override", check
        override = check["override"]
        assert (override["by"], bool(override["at"])) == ("human:ana@example.com", True)
        assert override.get("reason") is None and REASON not in json.dumps(answer)

    deployment_tier("development")
    for answer in await _answers(served, admin, org, ns):
        check = answer["tier_check"]
        assert (check["state"], check["deployment_tier"], check.get("override")) == (
            "mismatch",
            "development",
            None,
        )
        assert (answer["sync"]["status"], answer["sync"]["reason"]) == ("blocked", "tier_mismatch")


async def _loom(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str, str]:
    """`loom <argv>` as the console script parses it, in a thread: its exit code, standard
    output and standard error."""
    from server.cli import app

    capsys.readouterr()
    code = await asyncio.to_thread(app.main, argv)
    printed = capsys.readouterr()
    return code, printed.out, printed.err


async def test_the_cli_add_of_another_tier_says_how_to_add_it_and_adds_it_with_a_reason(
    served: httpx.AsyncClient,
    deployment_tier: Callable[[str], None],
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when `loom knowledge source add --tier` of another tier than the deployment's
    exits 0 without a reason, does not name the tier and the flag that adds it anyway, or
    when the add with `--tier-override-reason` is not stored with the override its audit
    row records. The command's requests go to the server in this process, whose upstream
    probe answers: a server in a process of its own would probe the real upstream."""
    from server.cli import knowledge_source as source_cli

    deployment_tier("production")
    org, ns = _scope(ch_client, "tier-cli")
    admin = _person(mint_test_token, org, ns, ["admin", "writer"], "ana@example.com")
    loop = asyncio.get_running_loop()

    def post_op(
        base_url: str, op: str, body: dict[str, Any], token: str, timeout: float = 90.0
    ) -> tuple[int, dict[str, Any]]:
        sent = _post(served, token, op, body)
        answer = asyncio.run_coroutine_threadsafe(sent, loop).result(timeout=300)
        return answer.status_code, dict(answer.json())

    monkeypatch.setattr(source_cli, "post_op", post_op)
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("LOOM_API_KEY", "LOOM_API_KEY_FILE", "LOOM_PROFILE", "LOOM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    key = tmp_path / "credential"
    key.write_text("read-only-source-credential", encoding="utf-8")
    # The hash of the acknowledgement the add sends, as its dry run answers it.
    body = _add(org, ns, tier="staging", tier_override_reason=REASON)
    ack = (await _acknowledged(served, admin, body))["collection_wide_ack"]
    page = json.dumps({"type": "page", "id": PAGE})
    argv = ["knowledge", "source", "add", "--namespace", ns, "--org", org, "--name", NAME]
    argv += ["--kind", "notion", "--item-json", page, "--credential-file", str(key)]
    argv += ["--collection-wide-ack", ack]
    argv += ["--tier", "staging", "--server-url", "http://loom.invalid", "--token", admin]

    code, _, err = await _loom(argv, capsys)
    assert code == 1, err
    *said, hint = err.strip().splitlines()
    assert any("'staging'" in line and "'production'" in line for line in said), err
    assert hint == source_cli._TIER_OVERRIDE_HINT
    assert retirement(ch_client, org, ns) == []

    code, out, err = await _loom([*argv, "--tier-override-reason", REASON], capsys)
    assert code == 0, err
    check = json.loads(out)["tier_check"]
    assert (check["state"], check["tier"], check["deployment_tier"]) == (
        "override",
        "staging",
        "production",
    )
    _digest_only(await _override_row(served, admin, org, ns), "staging", "production", REASON)


# ---- an assigned worker source ---------------------------------------------------------
WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
DIGEST = "ab" * 32
POLL = {"readers": ["pages"], "profile_digests": [DIGEST]}


async def _assigned(
    client: httpx.AsyncClient, mint_test_token: Any, ch_client: Any, org: str
) -> str:
    """`HOME`, the home of the agent whose subject is `WORKER`, holding the source
    `notes` assigned to it; the token of a person who administers `HOME`."""
    from server.core.ch import get_client

    seed_namespaces(
        ch_client,
        [{"org": org, "namespace": HOME, "owner_email": WORKER, "tags": ["machine:fleet"]}],
    )
    await grant_rows(get_client(), [grant_row(org, HOME, WORKER, "admin")])
    host = str(
        mint_test_token(
            org=org, namespaces=[HOME], roles=["admin"], subject="host", is_service_account=False
        )
    )
    made = await _post(
        client,
        host,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": HOME,
            "name": "notes",
            "worker_subject": WORKER,
            "upstream_rights": "none",
            "reader": "pages",
            "ref": "notes-1",
            "generation": 1,
            "profile_digest": DIGEST,
            "selection": "selected",
            "items": [{"id": "page-1"}, {"id": "page-2"}],
        },
    )
    assert made.status_code == 200, made.text[:300]
    return host


async def test_an_assigned_source_held_for_its_tier_starts_no_turn_and_loses_its_claim(
    served: httpx.AsyncClient,
    deployment_tier: Callable[[str], None],
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
) -> None:
    """Fails when a worker's claim starts a turn on an assigned source whose tier the
    deployment's no longer matches, or does not name it among the sources that wait for a
    person, or when a put under a claim taken before the deployment's tier changed is
    stored."""
    deployment_tier("staging")
    org = worker_source_org(unique_org("tier-worker"))
    host = await _assigned(served, mint_test_token, ch_client, org)
    worker = str(mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject=WORKER))
    named = {"org": org, "namespace": HOME, "name": "notes"}
    updated = await _post(served, host, "knowledge.source.update", {**named, "tier": "staging"})
    assert updated.status_code == 200, updated.text[:300]
    assert updated.json()["tier_check"]["state"] == "match"

    deployment_tier("production")
    claim = "knowledge.source.worker.claim"
    waiting = await _post(served, worker, claim, {"org": org, **POLL})
    assert waiting.status_code == 200, waiting.text[:300]
    assert waiting.json()["status"] == "none", waiting.text[:300]
    attention = [a for a in waiting.json()["attention"] if a["name"] == "notes"]
    assert [(a["namespace"], a["status"], a["reason"]) for a in attention] == [
        (HOME, "blocked", "tier_mismatch")
    ]

    deployment_tier("staging")
    claimed = await _post(served, worker, claim, {"org": org, **POLL})
    assert claimed.status_code == 200, claimed.text[:300]
    assert claimed.json()["status"] == "claimed", claimed.text[:300]
    deployment_tier("production")
    text = "# Rota\n\nThe lamp is trimmed at dusk."
    upload = {
        "document_id": "page-1",
        "revision": "r1",
        "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "title": "Page page-1",
        "mime_type": "text/markdown",
        "payload": text,
    }
    put = await _post(
        served,
        worker,
        "knowledge.source.worker.put",
        {**named, "claim": claimed.json()["claim"], **upload},
    )
    assert put.status_code == 409, put.text[:300]
    assert (put.json()["detail"]["code"], put.json()["detail"]["reason"]) == (
        "CLAIM_LOST",
        "tier_mismatch",
    )
