"""A repository's audience grants over HTTP on a server that requires a token, against a
real ClickHouse: `code.repo.set_access` with `audience_grants`, its refusals, the dry run
`public` takes, the stored row and its governance record, `code.repos` and `loom call`,
and the count of the lexical candidates an audience withheld from a search.

Each test registers a repository of its own (`Suite.repository`): a trunk on `main`, a
branch set not to take its readers and one taking them. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.auth import authz
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from tests.integration import test_branch_inheritance_set as inheritance_set
from tests.integration._cli_in_process import answer_here, run_cli
from tests.integration.test_branch_inheritance_set import Repository, Suite

# The branch inheritance cases' fixtures: a fresh org served in this process with sign-in
# required and the journal store on, and every process running branch inheritance.
suite = inheritance_set.suite
applied = inheritance_set.applied

pytestmark = pytest.mark.asyncio


async def _audience_row(suite: Suite, namespace: str) -> dict[str, Any] | None:
    from server.code.store.index import code_repo_audience

    return await code_repo_audience.read_one(suite.org, namespace)


def _fields(row: dict[str, Any]) -> dict[str, Any]:
    """A stored audience row, every field written, its `set_at` checked to be this
    call's."""
    set_at = row["set_at"]
    assert abs(naive_utc_now() - set_at) < timedelta(minutes=5), set_at
    return {k: int(v) if k == "config_generation" else v for k, v in row.items() if k != "set_at"}


async def _records(suite: Suite, namespace: str) -> list[tuple[str, str]]:
    """(effect, kind) of each governance record of the audience table on `namespace`."""
    rows = await get_client().query_all(
        "SELECT effect, kind FROM loom.governance_outbox "
        "WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'code_repo_audience' "
        "ORDER BY committed_at",
        params={"org": suite.org, "ns": namespace},
    )
    return [(str(r["effect"]), str(r["kind"])) for r in rows]


async def _listed(suite: Suite, token: str) -> dict[str, dict[str, Any]]:
    r = await suite.client.post(
        "/v1/code.repos",
        json={"org": suite.org},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text[:400]
    return {row["namespace"]: row for row in r.json()["repos"]}


async def _public_grants(suite: Suite, token: str, enabled: bool) -> None:
    """Turn the org's public grants on or off, as its org admin `token`: this process
    applies the change at once."""
    r = await suite.client.post(
        "/v1/org.set_public_grants",
        json={"org": suite.org, "enabled": enabled, "reason": "test"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text[:400]


async def _maintained(suite: Suite, classification: str) -> tuple[Repository, str]:
    repo = await suite.repository(classification, ("approval", "approval", "approval"))
    await suite.grant(repo.trunk, "dana", "admin")
    return repo, suite.token("dana", [repo.trunk, repo.b1, repo.b3], ["admin"])


async def test_a_maintainer_s_group_is_stored_journalled_and_listed(
    suite: Suite, applied: None
) -> None:
    """Fails when a maintainer's group on a standard trunk is not stored as theirs, is not
    recorded as a widening, or is not listed for the trunk and the branch that takes its
    readers, while the branch that keeps its own lists none."""
    repo, dana = await _maintained(suite, "standard")
    out = await suite.ok(dana, repo.trunk, audience_grants=["group:h"])
    assert (out["audience_grants"], out["audience_grants_source"]) == (["group:h"], "op")
    assert (out["applied_to"], out["left_unchanged"]) == ([repo.b3], [repo.b1])
    row = await _audience_row(suite, repo.trunk)
    assert row is not None
    assert _fields(row) == {
        "org": suite.org,
        "namespace": repo.trunk,
        "audience_grants": ["group:h"],
        "source": "op",
        "config_generation": 0,
        "config_digest": "",
    }
    assert ("widening", "code_repo_audience") in await _records(suite, repo.trunk)
    (subject,) = await suite.audit(1)
    assert subject["audience_grants"] == {
        "requested": ["group:h"],
        "from": [],
        "to": ["group:h"],
        "source": "op",
    }

    listed = await _listed(suite, dana)
    assert listed[repo.trunk]["audience_grants"] == ["group:h"]
    assert listed[repo.trunk]["audience_grants_source"] == "op"
    assert listed[repo.b1]["audience_grants"] == []

    # a branch that takes the trunk's readers takes its grants too, and sets none itself
    refused = await suite.call(dana, repo.b3, audience_grants=["group:g"])
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["reason"] == "audience_grants_inherited"
    # removing the group is a restriction
    await suite.ok(dana, repo.trunk, audience_grants=[])
    assert ("restrictive", "code_repo_audience") in await _records(suite, repo.trunk)


async def test_a_restricted_repository_refuses_public_and_a_maintainer_s_group(
    suite: Suite,
) -> None:
    """Fails when `public` is taken on a restricted repository, or a group from a
    maintainer who is no org admin; and when an org admin with a direct grant is refused."""
    repo, dana = await _maintained(suite, "restricted")
    refused = await suite.call(dana, repo.trunk, audience_grants=["public"])
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["reason"] == "public_grant_restricted"
    refused = await suite.call(dana, repo.trunk, audience_grants=["group:h"])
    assert refused.status_code == 403, refused.text[:300]
    assert await _audience_row(suite, repo.trunk) is None

    await suite.grant(repo.trunk, "alice", "admin")
    alice = suite.token("alice", [repo.trunk], ["admin", "org_admin"])
    out = await suite.ok(alice, repo.trunk, audience_grants=["group:h"])
    assert out["audience_grants"] == ["group:h"]


async def test_loom_call_answers_as_the_op_and_a_viewer_is_refused_by_both(
    suite: Suite,
    applied: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Fails when `code.repos` lists a maintainer's group on a standard trunk without its
    source or a branch's inheritance, when `loom call code.repo.set_access` with the same
    value answers otherwise than the op, or when a viewer of the trunk is not refused 403
    by both."""
    repo, dana = await _maintained(suite, "standard")
    await suite.ok(dana, repo.trunk, audience_grants=["group:h"])
    listed = await _listed(suite, dana)
    assert {
        ns: (
            listed[ns]["audience_grants"],
            listed[ns]["audience_grants_source"],
            listed[ns]["inherits_trunk_access"],
        )
        for ns in (repo.trunk, repo.b1, repo.b3)
    } == {
        repo.trunk: (["group:h"], "op", None),
        repo.b1: ([], "", False),
        repo.b3: (["group:h"], "op", True),
    }

    sent: list[int] = []  # the status of each `code.repo.set_access` the CLI sent

    async def answer(request: httpx.Request) -> httpx.Response:
        r = await suite.client.request(
            request.method, request.url.path, content=request.content, headers=request.headers
        )
        if request.url.path == "/v1/code.repo.set_access":
            sent.append(r.status_code)
        return httpx.Response(r.status_code, content=r.content, headers=r.headers)

    async def loom_call(token: str) -> tuple[int, str, str]:
        answer_here(answer, monkeypatch, tmp_path, token=token)
        argv = ["call", "code.repo.set_access", "--org", suite.org, "--namespace", repo.trunk]
        return await run_cli([*argv, 'audience_grants:=["group:h"]'], capsys)

    code, out, err = await loom_call(dana)
    assert (code, sent) == (0, [200]), err[:400]
    assert json.loads(out) == await suite.ok(dana, repo.trunk, audience_grants=["group:h"])

    await suite.grant(repo.trunk, "vic", "viewer")
    vic = suite.token("vic", [repo.trunk], ["viewer"])
    refused = await suite.call(vic, repo.trunk, audience_grants=["group:h"])
    assert refused.status_code == 403, refused.text[:300]
    code, _, err = await loom_call(vic)
    assert (code, sent[1:]) == (1, [403]), err[:400]
    assert refused.json()["detail"]["message"] in err


async def test_the_gate_refuses_a_restricted_repository_s_grants_as_any_change_of_it(
    suite: Suite,
) -> None:
    """Fails when an org admin who holds no direct grant on a restricted repository, or a
    platform admin whose token does not name it, changes its audience grants or is refused
    otherwise than for a change of its join policy; or when an org admin, whose token names
    the repository or another namespace, is not told that a grant to itself lets it in."""
    repo, _ = await _maintained(suite, "restricted")
    callers = {
        "org admin": suite.token("erin", [repo.trunk], ["admin", "org_admin"]),
        "org admin elsewhere": suite.token("erin", [repo.b1], ["admin", "org_admin"]),
        "platform admin": suite.token("pat", ["*"], ["platform_admin"]),
    }
    refused: dict[str, httpx.Response] = {}
    for who, token in callers.items():
        refused[who] = await suite.call(token, repo.trunk, audience_grants=["group:h"])
        assert refused[who].status_code == 403, (who, refused[who].text[:300])
        changed = await suite.call(token, repo.trunk, join_policy="closed")
        assert refused[who].text == changed.text, who
    assert await _audience_row(suite, repo.trunk) is None
    # An org admin administers access here, so the gate tells it the way in.
    for who in ("org admin", "org admin elsewhere"):
        assert authz.ORG_ADMIN_GRANTS_ITSELF in refused[who].text, who
    assert authz.ORG_ADMIN_GRANTS_ITSELF not in refused["platform admin"].text


async def test_a_maintainer_s_change_keeps_the_configuration_generation_it_replaces(
    suite: Suite,
) -> None:
    """Fails when a maintainer's write over a row an operator entry stored, whose entry has
    since released the key, stores generation 0 or the entry's digest: an older
    configuration that still sets the key would then take the row back."""
    from server.code.store.index import code_repo_audience

    repo, dana = await _maintained(suite, "standard")
    held = code_repo_audience.new_row(
        suite.org, repo.trunk, ["group:g"], source="config", generation=5, digest="d" * 64
    )
    await get_client().insert(code_repo_audience.TABLE, [held], settings={"async_insert": 0})
    await suite.ok(dana, repo.trunk, audience_grants=["group:h"])
    row = await _audience_row(suite, repo.trunk)
    assert row is not None
    assert _fields(row) == {
        "org": suite.org,
        "namespace": repo.trunk,
        "audience_grants": ["group:h"],
        "source": "op",
        "config_generation": 5,
        "config_digest": "",
    }


async def test_public_needs_an_org_admin_and_a_confirmed_dry_run(suite: Suite) -> None:
    """Fails when `public` is taken while the org's public grants are off, is stored
    without the hash of a dry run taken again, or when a restriction, or an opening of a
    repository another restriction left it on, leaves it stored."""
    from server.code.store.index import code_repo_audience

    repo, dana = await _maintained(suite, "standard")
    refused = await suite.call(dana, repo.trunk, audience_grants=["public"])
    assert refused.status_code == 403, refused.text[:300]

    await suite.grant(repo.trunk, "alice", "admin")
    alice = suite.token("alice", [repo.trunk], ["admin", "org_admin"])
    off = await suite.call(alice, repo.trunk, audience_grants=["public"])
    assert off.status_code == 403, off.text[:300]
    assert off.json()["detail"]["reason"] == "public_grants_off"
    await _public_grants(suite, alice, True)
    shown = await suite.ok(alice, repo.trunk, audience_grants=["public"])
    preview = shown["audience_preview"]
    assert preview["namespaces"] == [repo.trunk, repo.b3]
    assert len(preview["preview_sha256"]) == 64
    assert await _audience_row(suite, repo.trunk) is None

    await suite.grant(repo.trunk, "carol", "viewer")
    stale = await suite.call(
        alice, repo.trunk, audience_grants=["public"], preview_sha256=preview["preview_sha256"]
    )
    assert stale.status_code == 409, stale.text[:300]
    assert stale.json()["detail"]["reason"] == "preview_changed"

    fresh = (await suite.ok(alice, repo.trunk, audience_grants=["public"], dry_run=True))[
        "audience_preview"
    ]
    out = await suite.ok(
        alice, repo.trunk, audience_grants=["public"], preview_sha256=fresh["preview_sha256"]
    )
    assert out["audience_grants"] == ["public"] and out["audience_applied"] is not None

    await suite.ok(alice, repo.trunk, classification="restricted")
    row = await _audience_row(suite, repo.trunk)
    assert row is not None and row["audience_grants"] == []
    # `public` another restriction left stored goes with the opening
    left = code_repo_audience.new_row(
        suite.org, repo.trunk, ["group:h", "public"], source="op", generation=0, digest=""
    )
    await get_client().insert(code_repo_audience.TABLE, [left], settings={"async_insert": 0})
    await suite.ok(alice, repo.trunk, classification="standard", confirm=repo.trunk)
    row = await _audience_row(suite, repo.trunk)
    assert row is not None and row["audience_grants"] == ["group:h"]


async def _search(suite: Suite, token: str, namespaces: list[str], **body: Any) -> httpx.Response:
    """`code.search` over `namespaces`, the first named as `namespace` unless `body` names
    another or none (`namespace=None`)."""
    sent = {"org": suite.org, "namespace": namespaces[0], "namespaces": namespaces}
    sent |= {"query": "quota", **body}
    return await suite.client.post(
        "/v1/code.search",
        json={k: v for k, v in sent.items() if v is not None},
        headers={"Authorization": f"Bearer {token}"},
    )


async def test_a_repository_the_caller_cannot_read_is_missing_under_an_audience(
    suite: Suite, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader of a repository the group `g` reads names it in a search beside a
    repository they hold no grant on. Fails when the answer under the audience differs
    from the one for a name no repository holds, the name aside, or from the one for the
    caller alone, or when it counts anything withheld."""
    from server.auth import sharing

    async def groups(org: str) -> frozenset[str]:
        return frozenset({"group:g"})

    monkeypatch.setattr(sharing, "groups_with_members", groups)
    repo, dana = await _maintained(suite, "standard")
    await suite.ok(dana, repo.trunk, audience_grants=["group:g"])
    other = await suite.repository("standard", ("approval", "approval", "approval"))
    await suite.grant(repo.trunk, "tia", "viewer")
    tia = suite.token("tia", [repo.trunk], ["viewer"])
    ghost = f"code-ghost-{uuid.uuid4().hex[:6]}"

    hidden = await _search(suite, tia, [repo.trunk, other.trunk], audience="group:g")
    unknown = await _search(suite, tia, [repo.trunk, ghost], audience="group:g")
    alone = await _search(suite, tia, [repo.trunk, other.trunk])
    assert hidden.status_code == unknown.status_code == alone.status_code == 403, hidden.text
    assert hidden.text.replace(other.trunk, ghost) == unknown.text
    assert hidden.json()["detail"] == alone.json()["detail"]
    assert "withheld" not in hidden.text and "coverage" not in hidden.text


async def test_the_withheld_count_reads_the_named_namespaces_alone(suite: Suite) -> None:
    """Fails when the count of an audience's withheld namespaces counts another
    namespace's, another org's or another model's chunks, a chunk the lexical leg would not
    score, or more than its cap."""
    from server.code.store.index import CodeRepo

    tag = uuid.uuid4().hex[:6]
    held, other = f"code-held-{tag}", f"code-other-{tag}"

    def chunk(
        ns: str, path: str, lexemes: str, *, model: str = "m", org: str = suite.org
    ) -> dict[str, Any]:
        return {
            "org": org,
            "namespace": ns,
            "embedding_model": model,
            "path": path,
            "chunk_id": str(uuid.uuid4()),
            "content": "",
            "lexemes": lexemes,
            "embedding": [0.1] * 3072,
        }

    rows = [
        *(chunk(held, f"src/q{i}.py", "quota store") for i in range(4)),
        chunk(held, "src/p.py", "partial"),
        chunk(held, "lib/q.py", "quota"),
        chunk(held, "src/m.py", "quota", model="other"),
        chunk(held, "src/o.py", "quota", org=f"{suite.org}-other"),
        chunk(other, "src/q.py", "quota"),
    ]
    await get_client().insert("loom.code_chunks", rows, settings={"async_insert": 0})

    async def counted(cap: int) -> dict[str, int]:
        return await CodeRepo().lexical_candidate_counts(
            suite.org, [held], "m", ["quota"], path_prefix="src/", cap=cap
        )

    # a cap above the four matching chunks: any other row counted shows
    assert await counted(10) == {held: 4}
    assert await counted(3) == {held: 3}


async def _chunks(suite: Suite, namespace: str, n: int) -> None:
    """`n` chunks of `namespace` the lexical leg finds for the query "quota", under the
    deployment's embedding model."""
    from server.code.app.search.handler import _embedding_model_name

    rows = [
        {
            "org": suite.org,
            "namespace": namespace,
            "embedding_model": _embedding_model_name(),
            "path": f"src/quota_{i}.py",
            "chunk_id": str(uuid.uuid4()),
            "content": "",
            "lexemes": "quota store",
            "embedding": [0.1] * 3072,
        }
        for i in range(n)
    ]
    await get_client().insert("loom.code_chunks", rows, settings={"async_insert": 0})


def _served(r: httpx.Response) -> tuple[list[str], int | None]:
    """The namespaces a fan-out searched, and the matches its coverage counts withheld for
    the audience (None for no coverage block)."""
    assert r.status_code == 200, r.text[:400]
    answer = r.json()
    coverage = answer.get("coverage")
    withheld = None if coverage is None else coverage.get("withheld", {}).get("audience", 0)
    return answer["fanout"]["namespaces"], withheld


async def test_a_search_over_several_repositories_serves_what_each_audience_reads(
    suite: Suite, applied: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reader of A (an org-readable operator entry), S (restricted, served to `group:h`)
    and B (standard, served to no audience) searches all three. Fails when an audience is
    served a repository it does not read, refuses the whole search for one it does not
    read (named first, or the deployment's default namespace), or counts the withheld
    repositories' matches wrong; and when B, served to `public`, is served to it while
    the org's public grants are off."""
    from server.auth import sharing
    from server.code.app.index import repo_registry
    from server.settings import settings

    async def groups(org: str) -> frozenset[str]:
        return frozenset({"group:g", "group:h"})

    monkeypatch.setattr(sharing, "groups_with_members", groups)
    a = f"code-docs-{uuid.uuid4().hex[:6]}"
    entry = {"org": suite.org, "namespace": a, "repo": f"acme/{a}", "indexer": "external"}
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([{**entry, "org_readable": True}]))
    s_repo, _ = await _maintained(suite, "restricted")
    b_repo, _ = await _maintained(suite, "standard")
    s, b = s_repo.trunk, b_repo.trunk
    assert await repo_registry.read_registry()
    for namespace in (s, b):
        await suite.grant(namespace, "alice", "admin")
        await suite.grant(namespace, "tia", "viewer")
    alice = suite.token("alice", [s, b], ["admin", "org_admin"])
    await suite.ok(alice, s, audience_grants=["group:h"])
    await _chunks(suite, s, 2)
    await _chunks(suite, b, 3)
    tia = suite.token("tia", [a, s, b], ["viewer"])

    async def under(audience: str) -> tuple[list[str], int | None]:
        return _served(await _search(suite, tia, [a, s, b], audience=audience))

    assert await under("group:g") == ([a], 5)
    assert await under("group:h") == ([a, s], 3)
    assert await under("everyone") == ([a], 5)
    assert await under("public") == ([], 5)
    # a withheld repository named first, as `namespace` too, is counted, not refused
    assert _served(await _search(suite, tia, [s, a, b], audience="group:g")) == ([a], 5)

    await _public_grants(suite, alice, True)
    preview = (await suite.ok(alice, b, audience_grants=["public"]))["audience_preview"]
    await suite.ok(alice, b, audience_grants=["public"], preview_sha256=preview["preview_sha256"])
    assert await under("public") == ([b], 2)
    # while the org's public grants are off the stored grant serves no one
    await _public_grants(suite, alice, False)
    assert await under("public") == ([], 5)
    await _public_grants(suite, alice, True)
    assert await under("public") == ([b], 2)
    # the deployment's default namespace, which `public` does not read, refuses nothing
    monkeypatch.setattr(settings, "code_namespace", a)
    assert _served(await _search(suite, tia, [s, b], audience="public", namespace=None)) == (
        [b],
        2,
    )
