"""An admin separates, rotates and reviews the stored credentials, in order, through the
SDK CLI, against the answers each step's op serves.

Rotating the sealing root and resealing are the operator's host commands, tested where
they live; this journey enters after them, as the state they leave: every value Loom
holds opens under the sealing root, and the contract-mode tracker source names its feed's
last run. Then the org admin reviews `credentials.list`, a restricted namespace's admin
reviews its own, the platform admin disables an unused bot and revokes a departed
person's account, the next listing names neither, and the org admin's evidence pack holds
the listing's rows and verifies offline. The `credentials.list` answers are fixtures
under `tests/fixtures/journeys/`, each validated with the op's output model by
`test_assistant_journey_fixtures.py`; the pack is written by the server's own section
reader and stream body over the last of them.
"""

from __future__ import annotations

import asyncio
import base64
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli as sdk_cli

from server.core.sealed_columns import FEED_REFERENCE, USES_NOTE
from server.identity.api.models_credentials import CredentialsListOutput
from server.insights.app import compliance_sections as sections
from server.insights.domain.compliance import MANIFEST_SENTENCES
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._compliance_world import World, section_pages
from tests.unit._evidence_pack import capture, pack_bytes, plan_of

SERVER = "https://loom.example"
JOURNEYS = Path(__file__).resolve().parents[1] / "fixtures" / "journeys"
ORG_ADMIN, R1_ADMIN, PLATFORM = "ana@example.com", "rae@example.com", "ops@example.com"
# What would mark a credential's value in an answer or a pack.
VALUE_FIELDS = frozenset({"value", "secret", "token", "password", "private_key", "credential"})


def _answer(name: str) -> dict[str, Any]:
    held = json.loads((JOURNEYS / name).read_text(encoding="utf-8"))
    assert held["op"] == "credentials.list"
    return CredentialsListOutput.model_validate(held["answer"]).model_dump(mode="json")


def _jwt(subject: str) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256'})}.{part({'sub': subject, 'org': 'acme'})}.sig"


def _subject(request: httpx.Request) -> str:
    token = request.headers["authorization"].removeprefix("Bearer ")
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]


class _Deployment:
    """The server the CLI talks to: each listing as the caller's token reads it, the
    platform admin's two writes changing what the next listing answers, and the org
    admin's evidence pack."""

    def __init__(self, pack: bytes) -> None:
        self.reviewed = False
        self.pack = pack
        self.seen: list[tuple[str, str, dict[str, Any]]] = []

    def respond(self, request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content) if request.content else {}
        who, path = _subject(request), request.url.path
        self.seen.append((who, path, sent))
        if path == "/v1/credentials.list":
            if who == R1_ADMIN:
                return httpx.Response(200, json=_answer("credentials_list_namespace_admin.json"))
            name = "after_review" if self.reviewed else "org_admin"
            return httpx.Response(200, json=_answer(f"credentials_list_{name}.json"))
        if path == "/v1/admin/bots.disable" and who == PLATFORM:
            return httpx.Response(200, json={"disabled": sent["name"]})
        if path == "/v1/admin/revoke_subject" and who == PLATFORM:
            self.reviewed = True
            return httpx.Response(
                200,
                json={
                    "subjects": [sent["subject"]],
                    "org": sent["org"],
                    "revoked_at": "2026-03-02T09:05:00Z",
                    "reason": sent.get("reason", ""),
                    "issued_before": None,
                    "outright": [sent["subject"]],
                    "sessions": 0,
                    "tokens": 0,
                },
            )
        if path == "/v1/compliance.export":
            return httpx.Response(200, json=_plan(sent))
        if path == "/v1/compliance/pack":
            return httpx.Response(
                200, content=self.pack, headers={"content-type": "application/zip"}
            )
        return httpx.Response(404, json={"detail": {"code": "RESOURCE_NOT_FOUND"}})


def _plan(sent: dict[str, Any]) -> dict[str, Any]:
    return {
        "org": sent["org"],
        "since": sent["since"],
        "until": sent["until"],
        "role": "org_admin",
        "scope": "caller_reach",
        "scope_statement": MANIFEST_SENTENCES["org_admin"],
        "sections": [{"section": "credentials", "bytes": 2048}],
        "estimated_bytes": 2048,
        "max_bytes": 2 * 1024**3,
        "key_id": "ak-1",
        "stream": {"path": "/v1/compliance/pack", "body": sent},
    }


def _org_admins_pack(monkeypatch: pytest.MonkeyPatch, listing: dict[str, Any]) -> bytes:
    """The org admin's pack of the credentials section, its reader reading `listing`."""
    fake_audit_key(monkeypatch)
    capture(monkeypatch)
    world = World().install(monkeypatch)
    world.serve("credentials.list", "acme", None, listing)

    async def written() -> bytes:
        pages = {"credentials": await section_pages("credentials")}
        return await pack_bytes(plan_of(["credentials"]), pages)

    return asyncio.run(written())


def _call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], who: str, *argv: str
) -> Any:
    monkeypatch.setenv("LOOM_API_KEY", _jwt(who))
    assert sdk_cli.main(["call", *argv]) == 0, capsys.readouterr().err
    return json.loads(capsys.readouterr().out)


def _no_value(answer: Any) -> bool:
    if isinstance(answer, dict):
        return all(k not in VALUE_FIELDS and _no_value(v) for k, v in answer.items())
    if isinstance(answer, list):
        return all(_no_value(v) for v in answer)
    return True


def test_an_admin_separates_rotates_and_reviews_stored_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LOOM_BASE_URL", SERVER)
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    monkeypatch.chdir(tmp_path)
    after_review = _answer("credentials_list_after_review.json")
    server = _Deployment(_org_admins_pack(monkeypatch, after_review))
    real = httpx.AsyncClient

    def client(*args: Any, **kw: Any) -> httpx.AsyncClient:
        kw["transport"] = httpx.MockTransport(server.respond)
        return real(*args, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client)

    # Steps 1 to 3 enter as the state they leave: each value Loom holds opens under the
    # sealing root, and the tracker source's row names its feed's last run.
    # Step 4: the org admin's review.
    listed = _call(monkeypatch, capsys, ORG_ADMIN, "credentials.list")
    rows = {r["credential_id"]: r for r in listed["credentials"]}
    assert all(r["root"] == "sealing" for r in rows.values() if r["held_by"] == "loom")
    assert rows["cr-wiki-token"]["overdue"] and rows["cr-wiki-token"]["age_days"] > 365
    connection = rows["cr-reader-conn"]
    assert (
        connection["held_by"] == "operator_secret_store"
        and connection["reference"]["connection_id"]
    )
    assert {u["name"] for u in connection["uses"]} == {"crm", "tickets"}
    assert rows["cr-crm-profile"]["reference"]["worker_subject"] == "sa:sync-worker"
    feeds = [r for r in rows.values() if r["feed"] is not None]
    assert len(feeds) == 1 and feeds[0]["feed"]["reference"] == FEED_REFERENCE
    assert feeds[0]["feed"]["last_run_at"]
    bot_roles = [u for u in rows["cr-bot-b1"]["uses"] if u["kind"] == "bot_role"]
    assert [(u["namespace"], u["role"]) for u in bot_roles] == [("team", "viewer")]
    assert listed["uses_note"] == USES_NOTE and _no_value(listed)

    # Step 4b: a restricted namespace's admin reads its own namespace's rows, no bot key.
    own = _call(monkeypatch, capsys, R1_ADMIN, "credentials.list")
    assert {r["namespace"] for r in own["credentials"]} == {"r1"}
    assert all(r["uses"] and r["kind"] != "bot_key" for r in own["credentials"])
    assert own["uses_note"] == USES_NOTE and _no_value(own)
    assert not ({r["credential_id"] for r in own["credentials"]} & set(rows))

    # Step 4c: the platform admin disables the unused bot and revokes the departed
    # person's account; the next listing names neither.
    assert _call(monkeypatch, capsys, PLATFORM, "/v1/admin/bots.disable", "name=old-bot") == {
        "disabled": "old-bot"
    }
    revoked = _call(
        monkeypatch,
        capsys,
        PLATFORM,
        "/v1/admin/revoke_subject",
        "org=acme",
        "subject=dee@example.com",
    )
    assert revoked["outright"] == ["dee@example.com"]
    reviewed = _call(monkeypatch, capsys, ORG_ADMIN, "credentials.list")
    assert reviewed == after_review
    left = {r["credential_id"] for r in reviewed["credentials"]}
    assert left == set(rows) - {"cr-bot-old", "cr-dee-account"}

    # Step 5, a credential file the chart mounts, adds no answer. Step 6: the org admin
    # exports the evidence pack and verifies it offline.
    monkeypatch.setenv("LOOM_API_KEY", _jwt(ORG_ADMIN))
    export = ["compliance", "export", "--from", "2026-03-01", "--to", "2026-03-01"]
    assert sdk_cli.main([*export, "--sections", "credentials"]) == 0
    capsys.readouterr()
    [path] = tmp_path.glob("evidence-acme-*.zip")
    assert sdk_cli.main(["compliance", "verify", str(path)]) == 0
    assert capsys.readouterr().out.startswith("verified: ")
    with zipfile.ZipFile(path) as z:
        lines = z.read("credentials.jsonl").decode().splitlines()
        pack = b"".join(z.read(name) for name in z.namelist())
    assert [json.loads(line) for line in lines] == [
        sections.project("credentials", r) for r in reviewed["credentials"]
    ]

    # Outcome: no answer or pack byte holds a credential value, each credential is listed
    # to the admins of the scope that owns it, and the disabled bot's and the revoked
    # person's rows left every list.
    assert all(_no_value(json.loads(line)) for line in lines)
    assert ("9f" * 32).encode() not in pack  # the sync-worker profile's digest stays out
    assert {r["namespace"] for r in listed["credentials"] if r["owner_scope"] == "namespace"} == {
        "team"
    }
    assert b"cr-bot-old" not in pack and b"dee@example.com" not in pack
    assert [path for who, path, _ in server.seen if who == PLATFORM] == [
        "/v1/admin/bots.disable",
        "/v1/admin/revoke_subject",
    ]
