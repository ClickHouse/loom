"""curator.status against a live Loom + ClickHouse.

A namespace admin with a whole-namespace token reads the report; a writer, a token
narrowed to one user and an admin of another namespace are refused. The proposal counts
follow the queue as proposals are filed and decided. A fact with a harm report or a
failed graded run is flagged, and the write its finding names runs with the person's
new value and is refused once the fact changed; a high-sensitivity fact is listed with
no write. A fact whose linked code changed, or that carries the source-changed tag, is
stale. A namespace with no rows answers zeros.

The stale-link case runs the handler in-process against the same ClickHouse, since a
code link needs a registered repository; the rest go over HTTP.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NO_PROPOSALS = {
    "pending": 0,
    "oldest_days": 0,
    "filed_7d": 0,
    "decided_7d": 0,
    "over_scan_cap": False,
    "unavailable": "",
}
NO_FINDINGS: dict[str, Any] = {"items": [], "unavailable": ""}


class _Namespace:
    """One fresh namespace of a fresh org, and the tokens of the people who use it."""

    def __init__(self, client: httpx.AsyncClient, mint_test_token: Any) -> None:
        self.client = client
        self.org, self.ns = unique_org("curator"), f"cur-{uuid.uuid4().hex[:6]}"
        self.scope = {"org": self.org, "namespace": self.ns}
        self._mint = mint_test_token
        self.admin = self.token("admin")
        self.writer = self.token("writer")

    def token(self, role: str, *, namespace: str = "", **claims: Any) -> str:
        return self._mint(
            org=self.org,
            namespaces=[namespace or self.ns],
            roles=[role],
            subject=f"curator-{role}",
            **claims,
        )

    async def call(
        self, op: str, body: dict[str, Any] | None = None, *, token: str = "", expect: int = 200
    ) -> Any:
        r = await self.client.post(
            f"/v1/{op}",
            json={**self.scope, **(body or {})},
            headers={"Authorization": f"Bearer {token or self.admin}"},
        )
        assert r.status_code == expect, f"{op}: {r.status_code} {r.text[:400]}"
        return r.json()

    async def remember(self, key: str, value: Any, **more: Any) -> dict[str, Any]:
        return await self.call(
            "memory.set", {"agent": "bot", "memory_key": key, "value": value, **more}
        )

    async def served_hash(self, key: str) -> str:
        """The content hash `memory.get` serves for the fact, which a guarded write compares."""
        got = await self.call("memory.get", {"agent": "bot", "memory_key": key})
        return str(got["content_sha256"])

    async def report_harm(self, fact: dict[str, Any], weight: int) -> None:
        body = {"memory_id": fact["memory_id"], "outcome": "negative", "weight": weight}
        assert (await self.call("memory.outcome", body))["recorded"] is True

    async def status(self, *sections: str, **more: Any) -> dict[str, Any]:
        return await self.call("curator.status", {"sections": list(sections), **more})


@pytest.fixture
async def space(control_plane_url: str, mint_test_token: Any):
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:
        yield _Namespace(client, mint_test_token)


def _listed(section: dict[str, Any]) -> list[tuple[str, str, int]]:
    return [(i["memory_key"], i["code"], i["count"]) for i in section["items"]]


async def test_status_needs_admin_and_a_whole_namespace_scope(space: _Namespace) -> None:
    out = await space.call("curator.status")
    assert (out["proposals"], out["flagged"], out["stale"]) == (
        NO_PROPOSALS,
        NO_FINDINGS,
        NO_FINDINGS,
    )
    below = await space.call("curator.status", token=space.writer, expect=403)
    assert below["detail"]["code"] == "AUTH_INSUFFICIENT", below
    # An admin whose token reads one user's rows: the report counts the whole namespace.
    narrowed = space.token("admin", read_scope="own_user", read_user_id="u1")
    refused = await space.call("curator.status", token=narrowed, expect=403)
    assert refused["detail"]["code"] == "AUTH_INSUFFICIENT", refused
    assert "read scope" in refused["detail"]["message"]
    elsewhere = space.token("admin", namespace=f"{space.ns}-other")
    await space.call("curator.status", token=elsewhere, expect=403)
    await space.call("curator.status", {"sections": ["everything"]}, expect=422)
    await space.call("curator.status", {"limit": 51}, expect=422)


async def test_proposal_counts_follow_the_queue(space: _Namespace) -> None:
    await space.call("namespace.register", {"owner_email": "owner@example.com"})
    await space.remember("standing-fact", "Invoices go out on the first of the month.")
    for key in ("lesson-a", "lesson-b"):
        filed = await space.remember(key, f"A lesson a run drew, filed as {key}.", proposed=True)
        assert filed["status"] == "proposed"
    out = await space.status("proposals")
    assert out["proposals"] == {**NO_PROPOSALS, "pending": 2, "filed_7d": 2}
    # Only the section asked for is computed.
    assert (out["flagged"], out["stale"]) == (None, None)

    decided = await space.call(
        "memory.proposal_decide",
        {
            "decision": "reject",
            "memory_keys": ["lesson-b"],
            # A rejection names the text it rejects: `filed` is the write of lesson-b.
            "approved_sha256": {"lesson-b": filed["content_sha256"]},
            "reason": "restates lesson-a",
        },
    )
    assert decided["decided"] == 1, decided

    async def counted() -> bool:
        # A rejected proposal was still filed this week; the audit row lands after the write.
        want = {**NO_PROPOSALS, "pending": 1, "filed_7d": 2, "decided_7d": 1}
        return (await space.status("proposals"))["proposals"] == want

    await eventually(counted, description="one pending, two filed, one decided")


async def test_a_harmed_fact_is_flagged_and_its_apply_runs(
    space: _Namespace,
    control_plane_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    harmed = await space.remember("refund-window", "Refunds are accepted for 30 days.")
    # An object with a null field: the hash a read serves for it is not the stored column.
    plan = await space.remember("plan-terms", {"plan": "base", "discount": None})
    secret = await space.remember("door-code", "The side door opens with 4417.", sensitivity="high")
    await space.remember("retry-policy", "Uploads are retried three times.")
    await space.remember("office-hours", "Support answers from nine to five.")

    await space.report_harm(secret, 3)
    await space.report_harm(harmed, 2)
    await space.report_harm(plan, 1)
    run = await space.call("run.begin", {"agent": "bot", "goal": "answer a ticket"})
    await space.call(
        "run.complete",
        {"run_id": run["run_id"], "status": "completed", "memories_used": ["retry-policy"]},
    )
    await space.call("run.grade", {"run_id": run["run_id"], "grade": "fail", "source": "reviewer"})

    async def flagged() -> dict[str, Any] | None:
        section = (await space.status("flagged"))["flagged"]
        return section if len(section["items"]) == 4 else None

    section = await eventually(flagged, description="the harmed and the failed facts flagged")
    # Harm reports first, most first, then failed graded runs; the fact nothing happened
    # to is not listed.
    assert _listed(section) == [
        ("door-code", "harm_reported", 3),
        ("refund-window", "harm_reported", 2),
        ("plan-terms", "harm_reported", 1),
        ("retry-policy", "graded_fails", 1),
    ]
    assert [i["title"] for i in section["items"]] == [
        "Reported harmful",
        "Reported harmful",
        "Reported harmful",
        "Relied on by runs graded fail",
    ]
    hidden, first, nulled, _ = section["items"]
    # A high-sensitivity fact is listed, and no hash of it is cited: it names no write.
    assert (hidden["memory_id"], hidden["apply"]) == (secret["memory_id"], None)
    assert first["apply"]["args"] == {
        "org": space.org,
        "memory_id": harmed["memory_id"],
        "if_match_sha256": harmed["content_sha256"],
    }
    for item in section["items"][1:]:
        apply = item["apply"]
        assert (apply["op"], apply["via"], apply["args_complete"], apply["required_role"]) == (
            "memory.update_by_id",
            "op",
            False,
            "writer",
        )
        # The guard is the hash a read of the fact serves now.
        served = await space.served_hash(item["memory_key"])
        assert apply["args"]["if_match_sha256"] == served != ""

    # The command line prints the same findings, one line each, and no write argument.
    monkeypatch.setenv("LOOM_API_KEY", space.admin)
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    from loom import cli

    argv = ["curator", "status", "--namespace", space.ns, "--org", space.org]
    code = await asyncio.to_thread(cli.main, [*argv, "--server", control_plane_url], "loom")
    printed = capsys.readouterr()
    assert code == 0, printed.err
    assert printed.out.split("\n") == [
        "proposals: 0 pending, oldest 0 days; 0 filed and 0 decided in the last 7 days",
        "flagged: 4",
        "  Reported harmful (3): door-code  no guarded write",
        "  Reported harmful (2): refund-window  fix with memory.update_by_id",
        "  Reported harmful (1): plan-terms  fix with memory.update_by_id",
        "  Relied on by runs graded fail (1): retry-policy  fix with memory.update_by_id",
        "stale: 0",
        f"`loom curator status --namespace {space.ns} --json` prints each write's arguments.",
        "",
    ]
    assert harmed["content_sha256"] not in printed.out

    # A writer runs the named write with their own value added; it is refused once the
    # fact is no longer the one the report read.
    revised = await space.call(
        "memory.update_by_id",
        {**first["apply"]["args"], "value": "Refunds are accepted for 14 days."},
        token=space.writer,
    )
    assert revised["updated"] is True
    late = await space.call(
        "memory.update_by_id",
        {**first["apply"]["args"], "value": "Refunds are accepted for 60 days."},
        token=space.writer,
        expect=409,
    )
    assert late["detail"]["code"] == "PRECONDITION_FAILED", late
    got = await space.call("memory.get", {"agent": "bot", "memory_key": "refund-window"})
    assert got["value"] == "Refunds are accepted for 14 days."
    # The write named for the object with a null field runs too.
    priced = await space.call(
        "memory.update_by_id",
        {**nulled["apply"]["args"], "value": {"plan": "base", "discount": 10}},
        token=space.writer,
    )
    assert priced["updated"] is True
    # The harm report belongs to the fact, not to one version of it: the revised fact
    # stays listed, and its write is guarded by the hash of what it says now.
    again = (await space.status("flagged"))["flagged"]["items"][1]
    assert (again["memory_key"], again["apply"]["args"]["if_match_sha256"]) == (
        "refund-window",
        revised["content_sha256"],
    )


async def test_a_fact_with_a_stale_link_or_the_source_changed_tag_is_stale(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_curator import CuratorStatusInput
    from server.memory.app.code_link_reads import inputs_now
    from server.memory.app.curator_status import handle_curator_status
    from server.memory.app.write import handle_memory_set
    from server.memory.domain.decision_schema import SOURCE_CHANGED_TAG
    from server.memory.store import code_links
    from server.operations.base import Role
    from server.settings import settings

    await get_client().connect()
    org, tag = unique_org("curator"), os.urandom(3).hex()
    code_ns, ns = f"code-widgets-{tag}", f"agent-notes-{tag}"
    remote = "https://github.com/acme/widgets.git"
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    set_registry_repos(
        [
            RepoConfig(
                org=org,
                namespace=code_ns,
                repo="acme/widgets",
                git_dir="",
                git_remote=remote,
                git_branch="main",
                path_prefixes=("",),
                github_token="",
                source="registry",
            )
        ],
        frozenset(),
    )

    async def remember(key: str, value: str, tags: list[str]) -> Any:
        return await handle_memory_set(
            MemorySetInput(
                org=org, namespace=ns, agent="claude-code", memory_key=key, value=value, tags=tags
            )
        )

    async def stale(namespaces: tuple[str, ...]) -> Any:
        set_current_auth(
            AuthInfo(
                subject="admin@example.com",
                org=org,
                namespaces=namespaces,
                roles=(Role.ADMIN,),
                is_service_account=False,
            )
        )
        try:
            out = await handle_curator_status(
                CuratorStatusInput(org=org, namespace=ns, sections=["stale"])
            )
        finally:
            set_current_auth(None)
        assert (out.proposals, out.flagged) == (None, None)
        return out.stale

    try:
        linked = await remember(
            "reader-rule", "`Reader.read_rows` takes a limit", [repo_tag(remote)]
        )
        tagged = await remember(
            "pricing-table", "The base plan costs 20 a month.", [SOURCE_CHANGED_TAG]
        )
        await remember("office-hours", "Support answers from nine to five.", [])
        # The link the link pass leaves once the definition's body changed.
        (head,) = await code_links.memory_heads(org, [linked.memory_id])
        await get_client().insert(
            code_links.TABLE,
            [
                dict(
                    code_links.link_row(
                        org=org,
                        code_namespace=code_ns,
                        path="src/reader.py",
                        qualified_name="Reader.read_rows",
                        namespace=ns,
                        memory_id=linked.memory_id,
                        memory_key="reader-rule",
                        agent="claude-code",
                        inputs_hash=inputs_now(org, head),
                        state="changed",
                    )
                )
            ],
        )

        section = await stale((ns, code_ns))
        assert section.unavailable == ""
        assert [(i.memory_key, i.code, i.title, i.ref) for i in section.items] == [
            ("reader-rule", "stale_link", "Linked code changed", "src/reader.py::Reader.read_rows"),
            ("pricing-table", "source_changed", "Source document changed", ""),
        ]
        by_key = {i.memory_key: i for i in section.items}
        for key, written in (("reader-rule", linked), ("pricing-table", tagged)):
            apply = by_key[key].apply
            assert apply is not None and apply.op == "memory.update_by_id"
            assert apply.args == {
                "org": org,
                "memory_id": written.memory_id,
                "if_match_sha256": written.content_sha256,
            }
        # A link into a repository the caller may not read is not listed.
        assert [i.memory_key for i in (await stale((ns,))).items] == ["pricing-table"]
    finally:
        set_registry_repos([], frozenset())


async def test_an_empty_namespace_answers_zeros(space: _Namespace) -> None:
    out = await space.status()
    assert (out["proposals"], out["flagged"], out["stale"]) == (
        NO_PROPOSALS,
        NO_FINDINGS,
        NO_FINDINGS,
    )
    # Two sections at the smallest limit: empty lists, and no proposal count.
    one = await space.status("flagged", "stale", limit=1)
    assert (one["proposals"], one["flagged"], one["stale"]) == (None, NO_FINDINGS, NO_FINDINGS)
