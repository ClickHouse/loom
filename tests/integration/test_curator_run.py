"""A reviewed Curator plan and its recovery through the real SDK and server."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from loom.agent import Agent
from loom.curator_run import run
from loom.errors import AuthInsufficient
from loom.session_protection import SessionProtection

from tests.integration._eventually import eventually
from tests.integration._resources import auth_on_sync, unique_org
from tests.integration._spawn import loom_server


@pytest.fixture(scope="module")
def team_url(control_plane_url: str) -> Iterator[str]:
    # Without sign-in every namespace belongs to the sole caller. Curator requires a team.
    if auth_on_sync(control_plane_url):
        yield control_plane_url
    else:
        with loom_server("curator-team", {"LOOM_AUTH_REQUIRED": "true"}) as url:
            yield url


@pytest.fixture
def team_client(team_url: str, mint_test_token: Any, tmp_path: Path) -> Callable[[str], Agent]:
    org = unique_org("review-run")
    namespace = "shared-team"

    def client(role: str) -> Agent:
        token = mint_test_token(
            org=org, namespaces=[namespace], roles=[role], subject=role, is_service_account=False
        )
        # A second server on Lite cannot prove an unprotected client may write.
        return Agent(
            org,
            namespace,
            "editor" if role == "viewer" else "bot",
            api_key=token,
            base_url=team_url,
            session_protection=SessionProtection.create(base=tmp_path / role),
            declare_session_protection=True,
        )

    return client


@pytest.fixture
async def team(team_client: Callable[[str], Agent]):
    async with team_client("admin") as admin, team_client("writer") as writer:
        await admin.call("namespace.register", {"owner_email": "admin"})
        yield admin, writer


@pytest.fixture
async def reader(team_client: Callable[[str], Agent]):
    async with team_client("viewer") as client:
        yield client


async def test_a_review_leaves_the_callers_personal_namespace_alone(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org = unique_org("personal-review")
    owner = "individual"
    token = mint_test_token(
        org=org, namespaces=[owner], roles=["admin"], subject=owner, is_service_account=False
    )
    async with Agent(org, owner, "bot", api_key=token, base_url=control_plane_url) as admin:
        await admin.call("namespace.register", {"owner_email": owner})
        assert (await admin.call("namespace.get"))["own"]
        with pytest.raises(ValueError, match="active shared memory namespace"):
            await run(admin, now=datetime.now(UTC))


async def test_decisions_expiry_and_recovery(team: tuple[Agent, Agent], reader: Agent) -> None:
    admin, writer = team
    for key, kind in (("trial", "fact"), ("approved", "fact"), ("private-note", "preference")):
        await writer.call(
            "memory.set",
            {
                "memory_key": key,
                "value": "A distinct proposal about " + key,
                "memory_type": kind,
                "files": ["orders.py"] if kind == "fact" else [],
                "proposed": True,
            },
        )
    for i in range(3):
        started = await admin.call(
            "run.begin", {"goal": "check a proposal", "session_id": f"grade-{i}"}
        )
        rid = started["run_id"]
        await admin.call(
            "run.complete", {"run_id": rid, "status": "completed", "memories_used": ["approved"]}
        )
        await admin.call("run.grade", {"run_id": rid, "grade": "pass", "source": "reviewer"})
    for key, kind in (
        ("log", "episodic"),
        ("setting", "preference"),
        ("bypass", "fact"),
        ("bound", "fact"),
    ):
        await writer.call(
            "memory.set",
            {
                "memory_key": key,
                "value": "A distinct direct write about " + key,
                "memory_type": kind,
                **({"files": ["worker.py"]} if key == "bound" else {}),
            },
        )
    await admin.call("memory.pin", {"memory_key": "pinned", "value": "Keep this message"})
    with pytest.raises(AuthInsufficient):
        await run(writer, now=datetime.now(UTC))
    preview = await run(admin, now=datetime.now(UTC), weekly="bot")
    assert {r["memory_key"]: r["action"] for r in preview["items"]} == {
        "log": "expire",
        "setting": "expire",
        "bypass": "expire",
        "trial": "trial",
        "approved": "accept",
        "private-note": "reject",
    }
    assert not (await admin.call("memory.get", {"memory_key": "log"}))["expires_at"]
    assert (await admin.call("memory.proposals"))["total"] == 3
    before = await reader.call("memory.for_file", {"path": "orders.py"})
    assert before["hits"] == [] and before["rendered"] == ""
    for item in preview["items"]:
        item["selected"] = item["action"] != "trial"
    receipt = await run(admin, now=datetime.now(UTC), plan=preview, apply=True)
    assert len(receipt["items"]) == 5
    assert all(i["result"] == "applied" for i in receipt["items"]), receipt
    assert (await admin.call("memory.proposals"))["total"] == 1
    accepted = await admin.call("memory.get", {"memory_key": "approved"})
    assert accepted["status"] == "active" and accepted["verified_by"]

    # Both proposals name this file. Only the approved fact reaches the next editor.
    async def file_context() -> dict[str, Any] | None:
        out = await reader.call("memory.for_file", {"path": "orders.py"})
        return out if out["hits"] else None

    context = await eventually(file_context, description="the approved fact reaches the editor")
    assert [hit["memory_key"] for hit in context["hits"]] == ["approved"]
    assert accepted["value"] in context["rendered"]
    assert "A distinct proposal about trial" not in context["rendered"]

    for key in ("log", "setting", "bypass", "pinned", "bound", "approved"):
        saved = await admin.call("memory.get", {"memory_key": key})
        if key in ("log", "setting", "bypass"):
            assert saved["expires_at"] and saved["on_expire"] == "demote"
        else:
            assert not saved["expires_at"]
    with pytest.raises(ValueError, match="expired"):
        await run(
            admin,
            now=datetime.now(UTC) + timedelta(days=14),
            plan=receipt,
            recover=True,
            apply=True,
        )
    undo = await run(admin, now=datetime.now(UTC), plan=receipt, recover=True, apply=True)
    assert len(undo["items"]) == 4
    assert all(i["result"] == "applied" for i in undo["items"]), undo
    assert (await admin.call("memory.proposals"))["total"] == 2
    for key in ("log", "setting", "bypass"):
        assert not (await admin.call("memory.get", {"memory_key": key}))["expires_at"]


@pytest.mark.parametrize("proposal", [False, True])
@pytest.mark.parametrize("when", ["before_receipt", "before_recovery_write"])
async def test_recovery_cannot_undo_a_later_review_of_the_same_text(
    team: tuple[Agent, Agent], monkeypatch: pytest.MonkeyPatch, proposal: bool, when: str
) -> None:
    admin, writer = team
    key = "shift/notes"
    await writer.call(
        "memory.set",
        {
            "memory_key": key,
            "memory_type": "preference",
            "value": "The operator prefers paper for shift notes.",
            "proposed": proposal,
        },
    )
    preview = await run(admin, now=datetime.now(UTC))
    (item,) = preview["items"]
    assert item["action"] == ("reject" if proposal else "expire")
    item["selected"] = True
    call = admin.call
    changed: dict[str, Any] = {}

    async def replace() -> None:
        if proposal:
            for decision in ("reopen", "reject"):
                out = await call(
                    "memory.proposal_decide",
                    {
                        "memory_keys": [key],
                        "decision": decision,
                        "approved_sha256": {key: item["content_sha256"]},
                        "reason": "Reviewed again",
                    },
                )
                assert out["decided"] == 1
        else:
            await call(
                "memory.touch",
                {
                    "memory_key": key,
                    "ttl_seconds": 3600,
                    "on_expire": "demote",
                    "expire_reason": "Team review - preference",
                },
            )
        changed.update(await call("memory.get", {"memory_key": key}))
        assert changed["content_sha256"] == item["content_sha256"]

    async def interleave(op: str, *args: Any, **kwargs: Any) -> Any:
        data = args[0] if args else kwargs
        if when == "before_recovery_write" and (
            op == "memory.touch"
            or (op == "memory.proposal_decide" and data["decision"] == "reopen")
        ):
            await replace()
        answer = await call(op, *args, **kwargs)
        if when == "before_receipt" and (
            (op == "memory.apply" and not data.get("dry_run", True))
            or (op == "memory.proposal_decide" and data["decision"] == "reject")
        ):
            await replace()
        return answer

    monkeypatch.setattr(admin, "call", interleave)
    receipt = await run(admin, now=datetime.now(UTC), plan=preview, apply=True)
    (saved,) = receipt["items"]
    assert saved["result"] == "applied"
    recovered = await run(admin, now=datetime.now(UTC), plan=receipt, recover=True, apply=True)
    assert int(saved["saved_version"]) < changed["version"]
    assert recovered["items"][0]["result"] == "check"
    if when == "before_receipt":
        # A receipt made by reading back after the decision can name that next write.
        saved["saved_version"] = str(changed["version"])
        for apply in (False, True):
            older = await run(admin, now=datetime.now(UTC), plan=receipt, recover=True, apply=apply)
            assert older["items"][0]["result"] == "check"
            assert "last two versions" in older["items"][0]["detail"]
        assert saved.pop("version_source") == "write"
        for apply in (False, True):
            legacy = await run(
                admin, now=datetime.now(UTC), plan=receipt, recover=True, apply=apply
            )
            assert legacy["items"][0]["result"] == "check"
            assert "manually" in legacy["items"][0]["detail"]
    live = await call("memory.get", {"memory_key": key})
    assert live["version"] == changed["version"]
    if proposal:
        assert live["status"] == "rejected"
    else:
        assert live["expires_at"] == changed["expires_at"] and live["expires_at"]


async def test_expiry_preview_skips_rows_it_cannot_check_by_key(team: tuple[Agent, Agent]) -> None:
    admin, writer = team
    saved = {}
    for key, text in (
        ("", "An event without a key"),
        ("chunk:note", "A passage key"),
        ("log", "A normal event"),
    ):
        row = await writer.call(
            "memory.set", {"memory_key": key, "value": text, "memory_type": "episodic"}
        )
        saved[key] = row["memory_id"]
    preview = await run(admin, now=datetime.now(UTC))
    assert [(item["memory_key"], item["action"]) for item in preview["items"]] == [
        ("log", "expire")
    ]
    manual = next(note for note in preview["notes"] if "memory.get_by_id" in note)
    assert saved[""] in manual and saved["chunk:note"] in manual and saved["log"] not in manual
    preview["items"][0]["selected"] = True
    receipt = await run(admin, now=datetime.now(UTC), plan=preview, apply=True)
    assert receipt["items"][0]["result"] == "applied"
    for key, mid in saved.items():
        row = await admin.call("memory.get_by_id", {"memory_id": mid})
        assert row["found"] and bool(row["expires_at"]) == (key == "log")


async def test_curator_recovers_rejected_structured_proposals(team: tuple[Agent, Agent]) -> None:
    admin, writer = team
    values = {
        "staffing": {"reviewer": "next shift", "backup": None},
        "interval": {"hours": 2.0, "part": 0.25},
    }
    for key, value in values.items():
        await writer.call(
            "memory.set",
            {
                "memory_key": key,
                "value": value,
                "proposed": True,
                "memory_type": "preference",
            },
        )
    now = datetime.now(UTC)
    preview = await run(admin, now=now)
    assert {i["memory_key"] for i in preview["items"]} == set(values)
    for item in preview["items"]:
        assert item["action"] == "reject"
        item["selected"] = True
    receipt = await run(admin, now=now, plan=preview, apply=True)
    assert (await admin.call("memory.proposals"))["total"] == 0
    recovered = await run(admin, now=now, plan=receipt, recover=True, apply=True)
    assert len(recovered["items"]) == 2 and all(
        i["result"] == "applied" for i in recovered["items"]
    )
    assert (await admin.call("memory.proposals"))["total"] == 2


async def test_review_prefix_limits_the_preview_writes_and_recovery(
    team: tuple[Agent, Agent],
) -> None:
    admin, writer = team
    for key in ("billing/date", "billing/rule", "outside/text", "outside/note"):
        await writer.call(
            "memory.set",
            {
                "memory_key": key,
                "memory_type": "preference",
                "value": "Preferred format for " + key,
                "proposed": key in ("billing/rule", "outside/note"),
            },
        )
    now = datetime.now(UTC)
    preview = await run(admin, now=now, prefix="billing/")
    expected = {"billing/date": "expire", "billing/rule": "reject"}
    assert {i["memory_key"]: i["action"] for i in preview["items"]} == expected
    for item in preview["items"]:
        item["selected"] = True
    receipt = await run(admin, now=now, plan=preview, apply=True)
    assert receipt["prefix"] == preview["prefix"] == "billing/"
    assert len(receipt["items"]) == 2 and all(i["result"] == "applied" for i in receipt["items"])
    assert (await admin.call("memory.get", {"memory_key": "billing/date"}))["expires_at"]
    assert not (await admin.call("memory.get", {"memory_key": "outside/text"}))["expires_at"]
    pending = await admin.call("memory.proposals")
    assert [r["memory_key"] for r in pending["proposals"]] == ["outside/note"]
    undo = await run(admin, now=now, plan=receipt, recover=True, apply=True)
    assert undo["prefix"] == "billing/" and len(undo["items"]) == 2
    assert all(i["result"] == "applied" for i in undo["items"])
    assert not (await admin.call("memory.get", {"memory_key": "billing/date"}))["expires_at"]
    assert (await admin.call("memory.proposals"))["total"] == 2


async def test_merges_only_leaves_unrelated_proposals_and_expiry_out(
    team: tuple[Agent, Agent],
) -> None:
    admin, writer = team
    for key in ("pending", "direct"):
        await writer.call(
            "memory.set",
            {
                "memory_key": key,
                "value": "Show this sample in black and white " + key,
                "memory_type": "preference",
                "proposed": key == "pending",
            },
        )
    now = datetime.now(UTC)
    preview = await run(admin, now=now, merges_only="bot")
    assert preview["weekly"]["examined"] == 0
    assert preview["merges_only"] == "bot" and preview["items"] == []
    receipt = await run(admin, now=now, plan=preview, apply=True)
    assert receipt["items"] == [] and receipt["merges_only"] == "bot"
    assert (await admin.call("memory.proposals"))["total"] == 1
    assert not (await admin.call("memory.get", {"memory_key": "direct"}))["expires_at"]


async def test_selected_changes_expire_on_edit(team: tuple[Agent, Agent]) -> None:
    admin, writer = team
    await writer.call("memory.set", {"memory_key": "retry", "value": "Try twice."})
    plan = await run(admin, now=datetime.now(UTC))
    plan["items"][0]["selected"] = True
    await writer.call("memory.set", {"memory_key": "retry", "value": "Try once."})
    with pytest.raises(ValueError, match="changed"):
        await run(admin, now=datetime.now(UTC), plan=plan, apply=True)
    assert not (await admin.call("memory.get", {"memory_key": "retry"}))["expires_at"]


async def test_three_reading_sessions_rotate_at_five(team: tuple[Agent, Agent]) -> None:
    admin, writer = team
    value = "The release train leaves on Tuesday at noon according to src/other.py."
    # Text that is not the writer's own: the pin keeps its class and its trace.
    source = {"source_class": "imported", "source_trace": "notes/release.md"}
    proposal = await writer.call(
        "memory.set",
        {
            "memory_key": "release",
            "value": value,
            "proposed": True,
            "files": ["src/trains.py"],
            **source,
        },
    )
    await admin.call(
        "memory.proposal_decide",
        {
            "memory_keys": ["release"],
            "decision": "accept",
            "approved_sha256": {"release": proposal["content_sha256"]},
        },
    )
    for i in range(4):
        session = f"read-{min(i, 2)}"
        rid = (
            await writer.call("run.begin", {"goal": "read the release time", "session_id": session})
        )["run_id"]
        await writer.call("memory.get", {"memory_key": "release", "run_id": rid})
        await writer.call(
            "run.complete", {"run_id": rid, "status": "completed", "memories_used": ["release"]}
        )
    for i in range(5):
        await admin.call(
            "memory.pin", {"memory_key": f"old-{i}", "value": f"Keep release procedure {i}"}
        )

    async def ready() -> dict[str, Any] | None:
        data = await run(admin, now=datetime.now(UTC))
        return data if data["items"] else None

    plan = await eventually(ready, description="three sessions read the release fact")
    assert plan
    (choice,) = plan["items"]
    assert choice["sessions"] == 3 and choice["runs"] == 4
    choice["selected"] = True
    receipt = await run(admin, now=datetime.now(UTC), plan=plan, apply=True)
    assert receipt["items"][0]["result"] == "applied", receipt
    assert receipt["primer"]["pinned"] == 5
    saved = await admin.call("memory.get", {"memory_key": "release"})
    assert saved["pinned"] and saved["files"] == ["src/trains.py"]
    assert {field: saved[field] for field in source} == source
    assert not (await admin.call("memory.get", {"memory_key": choice["replace"]["memory_key"]}))[
        "pinned"
    ]


@pytest.mark.parametrize(
    "destination",
    [{"repo": "repo:aa6c006e85"}, {"files": ["src/retry.py"]}, {"gotcha": "Keep retries bounded."}],
)
async def test_convert_a_month_old_active_pin(
    team: tuple[Agent, Agent], destination: dict[str, Any]
) -> None:
    admin, writer = team
    guide = "## Gotchas\n\n## More\nKeep this section."
    await admin.call(
        "namespace.guide_set", {"content": guide, "expected_revision": 0, "note": "Team guide"}
    )
    await admin.call(
        "memory.pin", {"memory_key": "retry", "value": "Retries are bounded.", "tags": ["old"]}
    )
    pinned = await admin.call("memory.history", {"memory_key": "retry"})
    now = datetime.fromisoformat(pinned["rows"][0]["written_at"]).replace(tzinfo=UTC) + timedelta(
        days=30
    )
    started = await writer.call("run.begin", {"session_id": "read", "goal": "read a pin"})
    rid = started["run_id"]
    await writer.call("memory.get", {"memory_key": "retry", "run_id": rid})
    await writer.call(
        "run.complete", {"run_id": rid, "status": "completed", "memories_used": ["retry"]}
    )

    async def ready() -> dict[str, Any] | None:
        result = await run(admin, now=now)
        return result if result["items"] else None

    plan = await eventually(ready, description="the thirty-day pin was read")
    assert plan
    (item,) = plan["items"]
    assert item["action"] == "convert"
    item.update(selected=True, destination=destination)
    receipt = await run(admin, now=now, plan=plan, apply=True)
    assert receipt["items"][0]["result"] == "applied", receipt
    saved = await admin.call("memory.get", {"memory_key": "retry"})
    assert not saved["pinned"] and "old" in saved["tags"]
    if "files" in destination:
        assert saved["files"] == destination["files"]
    if "repo" in destination:
        assert destination["repo"] in saved["tags"]
    expected = (
        guide.replace("## More", "- Keep retries bounded.\n## More")
        if "gotcha" in destination
        else guide
    )
    assert (await admin.call("namespace.guide_get"))["content"] == expected


async def test_scheduled_team_maintenance(
    team: tuple[Agent, Agent], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker previews a scoped rule, applies it once and obeys a pause."""
    from server.core.ch import get_client
    from server.memory.app.curator_maintenance import maintain
    from server.settings import settings

    admin, writer = team
    monkeypatch.setattr(settings, "auth_required", True)
    rule = {
        "key_prefix": "logs/",
        "actions": ["episodic", "preference", "direct", "reject_preferences"],
        "expiry_days": 16,
    }

    async def save(mode: str) -> None:
        await admin.call(
            "namespace.register",
            {"owner_email": "admin", "proposal_policy": {"maintenance": {**rule, "mode": mode}}},
        )
        saved = (await admin.call("namespace.get"))["proposal_policy"]["maintenance"]
        assert saved["mode"] == mode and saved["key_prefix"] == "logs/"

    async def run_once() -> dict[str, int]:
        return await maintain(admin.org, admin.namespace, 90, lambda: None)

    await save("preview")
    for key, kind in (
        ("logs/log", "episodic"),
        ("logs/style", "preference"),
        ("logs/fact", "fact"),
        ("other/log", "episodic"),
        ("logs/pending", "preference"),
    ):
        await writer.call(
            "memory.set",
            {
                "memory_key": key,
                "value": "Distinct lesson about " + key,
                "memory_type": kind,
                "proposed": key == "logs/pending",
            },
        )

    ch = get_client()
    await ch.connect()
    try:
        preview = await run_once()
        assert preview == {"preview": 1, "matched": 4, "changed": 0, "skipped": 0, "incomplete": 0}
        assert not (await admin.call("memory.get", {"memory_key": "logs/log"}))["expires_at"]
        await save("apply")
        report = await run_once()
        assert report["changed"] == 4, report
        assert (await run_once())["matched"] == 0
        for key in ("logs/log", "logs/style", "logs/fact"):
            assert (await admin.call("memory.get", {"memory_key": key}))["expires_at"]
        assert not (await admin.call("memory.get", {"memory_key": "other/log"}))["expires_at"]
        assert not (await admin.call("memory.proposals"))["proposals"]
        await save("paused")
        assert await run_once() == {}
    finally:
        await ch.disconnect()


async def test_scheduled_pin_rotation(
    team: tuple[Agent, Agent], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full list can replace only an agent pin with a busier verified fact."""
    from server.core.ch import get_client
    from server.memory.app.curator_maintenance import maintain
    from server.settings import settings

    admin, writer = team
    monkeypatch.setattr(settings, "auth_required", True)
    rule = {
        "key_prefix": "tips/",
        "mode": "apply",
        "actions": ["pin", "rotate"],
        "pin_sessions": 2,
        "pin_cap": 1,
    }
    await admin.call(
        "namespace.register", {"owner_email": "admin", "proposal_policy": {"maintenance": rule}}
    )

    async def serve(key: str, count: int) -> None:
        proposal = await writer.call(
            "memory.set",
            {
                "memory_key": key,
                "value": "The release follows the checks described in " + key,
                "proposed": True,
            },
        )
        await admin.call(
            "memory.proposal_decide",
            {
                "memory_keys": [key],
                "decision": "accept",
                "approved_sha256": {key: proposal["content_sha256"]},
            },
        )
        for index in range(count):
            rid = (
                await writer.call(
                    "run.begin", {"goal": "check release details", "session_id": f"read-{index}"}
                )
            )["run_id"]
            await writer.call("memory.get", {"memory_key": key, "run_id": rid})
            await writer.call(
                "run.complete", {"run_id": rid, "status": "completed", "memories_used": [key]}
            )

    async def apply() -> dict[str, int] | None:
        result = await maintain(admin.org, admin.namespace, 90, lambda: None)
        return result if result.get("changed") else None

    ch = get_client()
    await ch.connect()
    try:
        await serve("tips/old", 2)
        assert await eventually(apply, description="Curator pins the verified fact")
        assert (await admin.call("memory.get", {"memory_key": "tips/old"}))["pinned"]
        await serve("tips/new", 3)
        assert await eventually(apply, description="Curator replaces its older pin")
        assert (await admin.call("memory.get", {"memory_key": "tips/new"}))["pinned"]
        assert not (await admin.call("memory.get", {"memory_key": "tips/old"}))["pinned"]
    finally:
        await ch.disconnect()
