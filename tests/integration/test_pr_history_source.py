"""An entry named after another GitHub repository than its remote, across the upgrade to the
build that reads by the remote, on a real store: what it holds of the other repository goes
before its first read, once, and only once no older server is live; nothing else goes
(`server.code.app.pr_history_source`, rule 863 of docs/architecture/rolling-upgrades.md).

The pass runs in this process against a fake GitHub that holds two repositories, `org/app`
and its fork `fork/app`, which share the number 7. The rows an older build left are written
as it wrote them.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.clients import github
from server.clients.github import GhItem, MergedPR, ReviewComment
from server.code.app import pr_history_source as source_step
from server.code.app import run_links
from server.code.app.index import repo_registry
from server.code.domain.index.repos import RepoConfig, registry_repos, set_registry_repos
from server.code.domain.run_links import RunRef
from server.code.store import backport_gaps
from server.code.store.index import CodeRepo, build_row, pr_decision_reads
from server.code.store.pr_reviews_rows import review_rows
from server.code.workers import pr_history as w
from server.core import governance_journal, instances, pg
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.paths import MIGRATIONS_DIR
from server.erasure.app import saga_steps, speaker_preview, speaker_saga
from server.erasure.domain import scopes
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.speaker_match import HashedPerson, SuppressionEntry
from server.erasure.store import pg_ledger
from server.knowledge.app import suppression
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import decision_sources
from server.settings import settings
from server.tasks.app.linked_runs import LinkedViews
from server.tasks.store.runs import RunSession
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NOW = naive_utc_now().replace(microsecond=0)
OLD_CURSOR = NOW - timedelta(days=2)  # where org/app's reads left the entry's cursors
HISTORY = (
    "code_pr_history",
    "code_gh_items",
    "code_pr_reviews",
    "code_pr_decision_reads",
    "code_review_briefs",
)
GATE = instances.schema_version()  # this build's
# The last migration before the gate's own file: the newest build that reads by the name.
# Read from the journal, so a constant set below the file's number lets that build through.
(_GATE_FILE,) = MIGRATIONS_DIR.glob("*_pr_history_source_gate.sql")
BEFORE = int(_GATE_FILE.name.partition("_")[0]) - 1


def _merged(repo: str, number: int, days_ago: int) -> MergedPR:
    at = NOW - timedelta(days=days_ago)
    who = repo.partition("/")[0]
    return MergedPR(
        number,
        f"{repo} {number}",
        who,
        [],
        f"{number:x}".rjust(40, "a" if who == "org" else "f"),
        at,
        at,
        files=[f"{who}_{number}.py"],
    )


def _open(repo: str, number: int) -> GhItem:
    who = repo.partition("/")[0]
    at = NOW - timedelta(days=1)
    return GhItem(number, True, "open", "", who, f"{repo} {number}", [], at, None, None, at)


# `fork/app` merged 3 before the old cursor and 4 after it; 7 is open in both.
MERGED = {"fork/app": [_merged("fork/app", 3, 20), _merged("fork/app", 4, 1)]}
OPEN = {"fork/app": [_open("fork/app", 7)], "org/app": [_open("org/app", 7)]}


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The fake GitHub: (read, repository) of each request it answered."""
    seen: list[tuple[str, str]] = []

    async def since(repo: str, _t: str, since: datetime | None, **_k: Any) -> list[MergedPR]:
        seen.append(("pulls", repo))
        return [p for p in MERGED.get(repo, []) if since is None or p.updated_at > since]

    async def window(repo: str, _t: str, day: str, **k: Any) -> AsyncIterator[MergedPR]:
        seen.append(("window", repo))
        for p in MERGED.get(repo, []):
            if p.merged_at.date().isoformat() == day and p.number not in k["skip"]:
                yield p

    async def items(repo: str, _t: str, since: datetime | None, **_k: Any) -> list[GhItem]:
        seen.append(("items", repo))
        return [i for i in OPEN.get(repo, []) if since is None or i.updated_at > since]

    async def comments(repo: str, _t: str, number: int, **_k: Any) -> list[ReviewComment]:
        seen.append(("reviews", repo))
        return [ReviewComment(number, "x.py", 1, repo, False, f"{repo} says", 0, NOW)]

    async def head(repo: str, _t: str, _number: int) -> tuple[str, str]:
        seen.append(("head", repo))
        return ("e" if repo == "fork/app" else "d") * 40, "b" * 40

    monkeypatch.setattr(github, "merged_prs_since", since)
    monkeypatch.setattr(github, "merged_prs_window", window)
    monkeypatch.setattr(github, "github_items_since", items)
    monkeypatch.setattr(github, "pr_review_comments", comments)
    monkeypatch.setattr(github, "pr_head_and_base", head)
    monkeypatch.setattr(settings, "code_gh_items_enabled", True)
    monkeypatch.setattr(settings, "code_pr_reviews_enabled", True)
    monkeypatch.setattr(settings, "code_pr_backfill_months", 1)
    monkeypatch.setattr(w, "_SEARCH_GAP_S", 0.0)
    return seen


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The live servers, by their last migration: this build's, until a test adds one."""
    live = {"this": GATE}

    async def read_live(_ch: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"instance_id": n, "schema_version": v} for n, v in live.items()]

    monkeypatch.setattr(instances, "read_live", read_live)
    return live


@pytest.fixture
async def entry(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., RepoConfig]]:
    """Adds an entry of a fresh org, read from GitHub unless its fields say otherwise. The
    registry's table holds none of them, so the step's read of it leaves the snapshot."""
    monkeypatch.setattr(repo_registry, "read_registry", AsyncMock(return_value=True))
    await get_client().connect()
    org = unique_org("prsource")
    added: list[RepoConfig] = []

    def add(name: str = "org/app", remote: str = "https://github.com/fork/app.git", **k: Any):
        fields: dict[str, Any] = {
            "org": org,
            "namespace": f"code-app-{uuid.uuid4().hex[:6]}",
            "repo": name,
            "git_dir": "",
            "git_remote": remote,
            "git_branch": "main",
            "path_prefixes": ("",),
            "github_token": "t",
            "source": "registry",
        }
        added.append(RepoConfig(**{**fields, **k}))
        set_registry_repos(added, frozenset())
        return added[-1]

    yield add
    set_registry_repos([], frozenset())


async def _older_build_read(cfg: RepoConfig, source: str = "org/app") -> None:
    """What the build before left in `cfg`'s namespace after reading `source`."""
    repo, key = CodeRepo(), {"org": cfg.org, "namespace": cfg.namespace}
    merged = [_merged(source, n, 3) for n in (4, 5000)]
    await repo.insert_rows(
        "code_pr_history",
        await w.pr_rows(repo, cfg.org, cfg.namespace, merged, repository=source),
    )
    await repo.insert_rows(
        "code_gh_items",
        [
            build_row(
                "code_gh_items",
                **key,
                number=n,
                is_pr=True,
                state="open",
                author="org",
                title=f"{source} {n}",
                opened_at=NOW,
                updated_at=OLD_CURSOR,
                head_sha="d" * 40,
                base_sha="c" * 40,
                files=["old.py"],
            )
            for n in (7, 5001)
        ],
    )
    said = ReviewComment(99, "old.py", 1, "org", False, "org says", 0, NOW)
    await repo.insert_rows("code_pr_reviews", review_rows(cfg.org, cfg.namespace, 4, [said]))
    await repo.insert_rows(
        "code_review_briefs",
        [build_row("code_review_briefs", **key, pr_number=4, merge_sha="a" * 40, payload="{}")],
    )
    await backport_gaps.CodeBackportGapsRepo().insert_rows(
        [
            backport_gaps.build_gap_row(
                org=cfg.org,
                code_namespace=cfg.namespace,
                branch_namespace="code-app-1-0",
                pr_number=4,
                settled=1,
                pr_title="org/app 4",
                pr_merged_at=NOW,
            )
        ]
    )
    await pr_decision_reads.enqueue(
        get_client(),
        [
            pr_decision_reads.ReadRow(
                org=cfg.org,
                namespace=cfg.namespace,
                pr_number=4,
                body_sha256="0" * 64,
                repo_id="r",
                title="org/app 4",
                body="org/app's decision",
                block_claims=(),
                files=(),
                merged_at=NOW,
                author_association="",
                forge="github",
                queued_at=NOW,
            )
        ],
    )
    for cursor in ("pr_cursor", "gh_items_cursor"):
        await repo.set_state(cfg.org, cfg.namespace, cursor, OLD_CURSOR.isoformat())
    walked = (NOW.date() - timedelta(days=60)).isoformat()  # the walk was past the window
    await repo.set_state(cfg.org, cfg.namespace, "pr_backfill_date", walked)


def key_of(cfg: RepoConfig) -> dict[str, str]:
    return {"org": cfg.org, "ns": cfg.namespace}


async def _rows(cfg: RepoConfig, table: str) -> list[dict[str, Any]]:
    return await get_client().query_all(
        f"SELECT * FROM loom.{table} FINAL WHERE org = {{org:String}} "
        "AND namespace = {ns:String} ORDER BY ALL",
        {"org": cfg.org, "ns": cfg.namespace},
    )


async def _held(cfg: RepoConfig) -> dict[str, list[dict[str, Any]]]:
    return {table: await _rows(cfg, table) for table in HISTORY}


async def _verdicts(cfg: RepoConfig) -> dict[int, backport_gaps.FixStamp]:
    return await backport_gaps.CodeBackportGapsRepo().fix_stamps(cfg.org, cfg.namespace)


async def _titles(cfg: RepoConfig) -> dict[str, list[str]]:
    return {
        table: sorted(r["title"] for r in await _rows(cfg, table))
        for table in ("code_pr_history", "code_gh_items")
    }


async def _state(cfg: RepoConfig) -> dict[str, str]:
    rows = await _rows(cfg, "code_index_state")
    return {r["state_key"]: r["state_value"] for r in rows}


FORKS_OWN = {"code_pr_history": ["fork/app 3", "fork/app 4"], "code_gh_items": ["fork/app 7"]}


async def test_the_entry_holds_its_remotes_history_alone(
    entry: Callable[..., RepoConfig], asked: list[tuple[str, str]], fleet: dict[str, int]
) -> None:
    cfg = entry()
    await _older_build_read(cfg)
    result = await w.run_pass()
    assert result.errors == []
    # 7 carries nothing of org/app's 7, and 3, from before the old cursor, was read.
    [seven] = await _rows(cfg, "code_gh_items")
    assert (seven["number"], seven["title"], seven["author"]) == (7, "fork/app 7", "fork")
    assert (seven["head_sha"], seven["base_sha"], seven["files"]) == ("e" * 40, "b" * 40, [])
    # org/app's 5000 and 5001, whose numbers the fork never used, are gone.
    assert await _titles(cfg) == FORKS_OWN
    assert {r["body"] for r in await _rows(cfg, "code_pr_reviews")} == {"fork/app says"}
    assert await _rows(cfg, "code_pr_decision_reads") == []
    assert await _rows(cfg, "code_review_briefs") == []
    assert await _verdicts(cfg) == {}
    assert (await _state(cfg))["pr_history_source"] == "fork/app"
    assert {repo for _, repo in asked} == {"fork/app"}


async def test_a_step_cut_short_is_done_again_and_a_finished_one_is_not(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = entry()
    await _older_build_read(cfg)
    real, cut = CodeRepo.set_state, []

    async def stop_at_the_record(self: Any, org: str, ns: str, key: str, *a: Any, **k: Any) -> None:
        if key == "pr_history_source" and not cut:
            cut.append(key)
            raise ConnectionError("cut before the record")
        await real(self, org, ns, key, *a, **k)

    monkeypatch.setattr(CodeRepo, "set_state", stop_at_the_record)
    first = await w.run_pass()
    assert first.errors == [f"{cfg.label}: ConnectionError: cut before the record"]
    assert asked == []  # nothing is read before the record stands
    assert "pr_history_source" not in await _state(cfg)

    assert (await w.run_pass()).errors == []
    assert await _titles(cfg) == FORKS_OWN
    held = await _held(cfg)
    await w.run_pass()
    again = await _held(cfg)
    # The third pass read nothing new and deleted nothing: the same rows, versions included.
    assert again["code_pr_history"] == held["code_pr_history"]
    assert again["code_pr_reviews"] == held["code_pr_reviews"]


async def test_an_entry_waits_for_older_servers_and_the_others_do_not(
    entry: Callable[..., RepoConfig], asked: list[tuple[str, str]], fleet: dict[str, int]
) -> None:
    waits, reads = entry(), entry("fork/app")
    await _older_build_read(waits)
    before, state = await _held(waits), await _state(waits)
    fleet["older"] = BEFORE
    result = await w.run_pass()
    assert await _held(waits) == before and await _state(waits) == state
    assert await _titles(reads) == FORKS_OWN
    assert result.errors == []
    assert {kind for kind, _ in asked} >= {"pulls", "items", "window"}
    assert [kind for kind, _ in asked].count("pulls") == 1  # the other entry's

    asked.clear()
    fleet["older"] = GATE
    await w.run_pass()
    assert await _titles(waits) == FORKS_OWN


async def test_an_entry_the_waiting_pass_names(
    entry: Callable[..., RepoConfig], asked: list[tuple[str, str]], fleet: dict[str, int]
) -> None:
    cfg = entry()
    fleet["older"] = BEFORE
    result = await w.run_pass()
    assert result.note == (
        f"{cfg.label}: PR history not read: it is collected again from fork/app once every "
        "live Loom server runs this version"
    )
    assert asked == []


@pytest.mark.parametrize(
    ("name", "remote", "source"),
    [
        ("org/app", "https://github.com/org/app.git", "org/app"),
        ("Org/App", "https://github.com/org/app.git", "org/app"),
        ("org/app", "", "org/app"),
    ],
)
async def test_an_entry_named_as_its_remote_keeps_what_it_holds(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    name: str,
    remote: str,
    source: str,
) -> None:
    cfg = entry(name, remote)
    await _older_build_read(cfg, source)
    assert list(await _verdicts(cfg)) == [4]
    fleet["older"] = BEFORE  # it never waits
    held = await _held(cfg)
    await w.run_pass()
    after = await _held(cfg)
    assert [r for r in after["code_pr_history"] if r["pr_number"] == 5000] == [
        r for r in held["code_pr_history"] if r["pr_number"] == 5000
    ]
    assert after["code_review_briefs"] == held["code_review_briefs"]
    assert list(await _verdicts(cfg)) == [4]
    assert after["code_pr_decision_reads"] == held["code_pr_decision_reads"]
    # The updated 7 keeps the head the row held, as every items sync does.
    seven = next(r for r in after["code_gh_items"] if r["number"] == 7)
    assert (seven["head_sha"], seven["files"]) == ("d" * 40, ["old.py"])
    assert "pr_history_source" not in await _state(cfg)
    assert {repo.lower() for _, repo in asked} == {"org/app"}


async def test_a_forgejo_or_git_entry_named_apart_keeps_what_it_holds(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.clients import forgejo

    since: list[datetime] = []

    async def merged(_api: str, _t: str, at: datetime, **_k: Any) -> list[MergedPR]:
        since.append(at)
        return []

    monkeypatch.setattr(forgejo, "merged_prs_since", merged)
    forge = entry("acme/widgets", "https://git.example.com/team/app.git", forge="forgejo")
    mirror = entry("acme/widgets", "https://git.example.com/team/app.git", forge="git")
    assert (forge.pr_source, mirror.pr_source) == ("forgejo", "git")
    for cfg in (forge, mirror):
        await _older_build_read(cfg, "team/app")
    held = [await _held(cfg) for cfg in (forge, mirror)]
    states = [await _state(cfg) for cfg in (forge, mirror)]
    await w.run_pass()
    assert [await _held(cfg) for cfg in (forge, mirror)] == held
    assert [await _state(cfg) for cfg in (forge, mirror)] == states
    assert since == [OLD_CURSOR] and asked == []


async def test_an_entry_that_could_read_nothing_before_loses_nothing(
    entry: Callable[..., RepoConfig], asked: list[tuple[str, str]], fleet: dict[str, int]
) -> None:
    """The entry of a repository named by another host, which GitHub answered 404: it holds
    no history, so the step writes its record and deletes no row."""
    cfg = entry("git.example.com/team/app")
    deleted: list[str] = []
    real = type(get_client()).execute

    async def execute(self: Any, sql: str, *a: Any, **k: Any) -> Any:
        if (
            "DELETE FROM loom.code_" in sql
            and "code_index_state" not in sql
            and "code_run_links" not in sql
        ):
            deleted.append(sql)
        return await real(self, sql, *a, **k)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(type(get_client()), "execute", execute)
        assert (await w.run_pass()).errors == []
    assert deleted == []
    assert await _titles(cfg) == FORKS_OWN
    assert (await _state(cfg))["pr_history_source"] == "fork/app"


async def test_the_code_the_vectors_and_the_memories_stay(
    entry: Callable[..., RepoConfig], asked: list[tuple[str, str]], fleet: dict[str, int]
) -> None:
    from server.memory.api.models_crud import MemoryGetInput, MemorySetInput
    from server.memory.app.handlers import handle_memory_get, handle_memory_set

    cfg = entry()
    other = entry()  # a second entry, whose history is no concern of the first's step
    key = {"org": cfg.org, "namespace": cfg.namespace}
    repo = CodeRepo()
    await _older_build_read(cfg)
    await repo.insert_rows(
        "code_files", [build_row("code_files", **key, path="a.py", lang="python")]
    )
    await repo.insert_rows(
        "code_chunks",
        [
            build_row(
                "code_chunks",
                **key,
                embedding_model=settings.embedding_model,
                path="a.py",
                chunk_id=str(uuid.uuid4()),
                content="def a(): ...",
                embedding=[0.5] * settings.embedding_dim,
                embedding_dim=settings.embedding_dim,
            )
        ],
    )
    await repo.insert_rows(
        "code_context_packs",
        [build_row("code_context_packs", **key, pr_number=4, merge_commit_sha="f" * 40, pack="p")],
    )
    await repo.set_state(cfg.org, cfg.namespace, "git_head", "f" * 40)
    who = {**key, "agent": "a", "memory_key": "why"}
    await handle_memory_set(MemorySetInput(**who, value="org/app#4 decided the part size"))
    kept = ("code_files", "code_chunks", "code_context_packs")
    before = {t: await _rows(cfg, t) for t in kept}
    assert all(before.values())

    await repo.set_state(other.org, other.namespace, "pr_history_source", "fork/app")
    await _older_build_read(other, "fork/app")
    others = await _rows(other, "code_review_briefs")

    assert (await w.run_pass()).errors == []
    assert await _titles(cfg) == FORKS_OWN
    assert {t: await _rows(cfg, t) for t in kept} == before
    # The pack is of org/app's 4, and is not listed with the title of the fork's.
    [pack], _ = await repo.list_context_packs(**key_of(cfg), limit=9, offset=0, pr_number=4)
    assert (pack["title"], pack["author"]) == ("", "")
    assert (await _state(cfg))["git_head"] == "f" * 40
    found = await handle_memory_get(MemoryGetInput(**who))
    assert found.value == "org/app#4 decided the part size"
    assert await _rows(other, "code_review_briefs") == others


@pytest.mark.parametrize("command", ["prs", "reviews", "items", "assignees"])
async def test_a_backfill_command_takes_the_same_step(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
) -> None:
    from server.cli import code_prs

    async def assignees(repo: str, _t: str, **_k: Any) -> dict[int, list[str]]:
        asked.append(("assignees", repo))
        return {4: ["ann"]}

    async def connected(_ch: Any, _args: Any) -> None:
        return None

    monkeypatch.setattr(github, "merged_pr_assignees", assignees)
    monkeypatch.setattr(code_prs, "connect_code_plane", connected)
    cfg = entry()
    monkeypatch.setattr(code_prs, "_repo_cfg", lambda _args: cfg)
    await _older_build_read(cfg)
    before = await _held(cfg)
    args = argparse.Namespace(
        org=cfg.org, namespace=cfg.namespace, months=1, max_prs=100, prs=100, pages=5, since=""
    )
    run = getattr(code_prs, f"_backfill_{command}")
    fleet["older"] = BEFORE
    assert await run(args) == 1
    assert "once every live Loom server runs this version" in capsys.readouterr().err
    assert await _held(cfg) == before and asked == []

    del fleet["older"]
    assert await run(args) == 0
    titles = await _titles(cfg)
    assert titles == {
        "code_pr_history": FORKS_OWN["code_pr_history"] if command == "prs" else [],
        "code_gh_items": FORKS_OWN["code_gh_items"] if command == "items" else [],
    }
    assert (await _state(cfg))["pr_history_source"] == "fork/app"


def _merge_time(citation: str) -> datetime:
    """When the PR `citation` names merged; `org/app`'s all merged at one time."""
    repo, _, number = citation.removeprefix("pr:github.com/").partition("#")
    own = {p.number: p.merged_at for p in MERGED["fork/app"]} if repo == "fork/app" else {}
    return own.get(int(number), NOW - timedelta(days=3))


async def _mined(
    cfg: RepoConfig, key: str, citation: str, namespace: str = "", **over: Any
) -> None:
    """A live decision read back from the PR `citation` names, as its lineage edge holds it,
    naming no author; `over` replaces columns of the edge."""
    edge = LineageEdge(
        org=cfg.org,
        key=(namespace or cfg.namespace, EXTRACTOR_AGENT, "-", "-", key),
        doc_namespace=cfg.namespace,
        source_uri=citation,
        memory_id=str(uuid.uuid4()),
        section="",
        doc_revision=0,
        origin="document",
        item_type="pr_description",
        item_time=_merge_time(citation),
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
    )
    await decision_sources.write_edges([replace(edge, **over)])


async def _decisions(cfg: RepoConfig) -> dict[str, list[str]]:
    """Each decision still read back from a PR of the entry -> the person keys of its edge."""
    rows = await get_client().query_all(
        "SELECT memory_key, speaker_keys FROM loom.decision_sources FINAL"
        " WHERE org = {org:String} AND doc_namespace = {ns:String} AND state != 'deleted'",
        {"org": cfg.org, "ns": cfg.namespace},
    )
    return {r["memory_key"]: list(r["speaker_keys"]) for r in rows}


async def _erase(cfg: RepoConfig, login: str) -> None:
    """The step of a person's erasure that purges the decisions quoting them, for a request
    naming the person by a code-host login alone."""
    request = {
        "namespaces": [cfg.namespace],
        "identifiers": {"upstream_ids": [f"github:{login}"]},
        "selection": {},
        "titles": {},
        "retitle_later": False,
        "include_naming_decisions": False,
    }
    asked = scopes.parse_speaker_scope(json.dumps(request))
    stored = scopes.hash_speaker_scope(
        cfg.org, asked, preview_sha256="", narrowed={}, decisions_reach="org"
    )
    scope = scopes.parse_speaker_scope(stored)
    row = {
        "org": cfg.org,
        "id": str(uuid.uuid4()),
        "scope_type": "speaker",
        "scope_value": stored,
        "requested_at": NOW,
    }
    if pg.enabled():
        await pg_ledger.record(row)
    run = speaker_saga.SpeakerRun(
        org=cfg.org,
        erasure_id=row["id"],
        scope=scope,
        person=HashedPerson.of_scope(cfg.org, scope),
        detail=speaker_saga._fresh_detail(),
        requested_at=NOW,
        actor="human:ada",
        reference="T-7",
        namespaces=scope.namespaces,
    )
    await speaker_saga.step_decisions(run)


@pytest.mark.parametrize("cited", ["Org/App", "org/app"])
async def test_an_erasure_finds_a_decision_citing_either_spelling_of_the_repository(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    cited: str,
) -> None:
    cfg = entry("Org/App", "https://github.com/org/app.git")
    await _older_build_read(cfg)  # 4 is org's
    await _mined(cfg, "theirs", f"pr:github.com/{cited}#4")
    await _mined(cfg, "unread", f"pr:github.com/{cited}#6")
    assert (await w.run_pass()).errors == []
    await _erase(cfg, "org")
    assert list(await _decisions(cfg)) == ["unread"]


@pytest.mark.parametrize(("who", "left"), [("org", ["fork4"]), ("fork", ["org4", "org4too"])])
async def test_each_author_of_a_number_two_repositories_share_is_erased_alone(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    who: str,
    left: list[str],
) -> None:
    """The step deletes the row that says who wrote org/app's 4; its decisions, one of them
    in another namespace, still go with their author, and no other's do: not that of
    fork/app's 4, whose decision was there before the step and named no author."""
    cfg = entry()
    await _older_build_read(cfg)
    await _mined(cfg, "org4", "pr:github.com/org/app#4")
    await _mined(cfg, "org4too", "pr:github.com/org/app#4", namespace="notes")
    await _mined(cfg, "fork4", "pr:github.com/fork/app#4")
    assert (await w.run_pass()).errors == []
    assert await _titles(cfg) == FORKS_OWN
    await _erase(cfg, who)
    assert sorted(await _decisions(cfg)) == left


@pytest.mark.parametrize("stepped", [False, True])
async def test_a_document_stored_at_a_prs_address_stays(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    stepped: bool,
) -> None:
    """The author's erasure takes the decision read back from org/app's 4 and leaves the one
    mined from a document whose address has a PR's shape, before the step and after it."""
    cfg = entry()
    await _older_build_read(cfg)
    await _mined(cfg, "org4", "pr:github.com/org/app#4")
    document = {"item_type": "other_document", "doc_revision": 2}
    await _mined(cfg, "document", "pr:github.com/Org/App#4", **document)
    if stepped:
        assert (await w.run_pass()).errors == []
        assert await _decisions(cfg) == {"org4": ["uid:github:org"], "document": []}
    await _erase(cfg, "org")
    assert await _decisions(cfg) == {"document": []}


async def test_an_erasure_before_the_step_finds_the_decision_too(
    entry: Callable[..., RepoConfig], asked: list[tuple[str, str]], fleet: dict[str, int]
) -> None:
    """While an older server holds the step back, the stored history is still org/app's."""
    cfg = entry()
    await _older_build_read(cfg)
    await _mined(cfg, "org4", "pr:github.com/org/app#4")
    fleet["older"] = BEFORE
    await w.run_pass()
    await _erase(cfg, "fork")
    assert list(await _decisions(cfg)) == ["org4"]
    await _erase(cfg, "org")
    assert await _decisions(cfg) == {}


async def test_the_step_keeps_the_author_of_a_cited_pr_and_no_other(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of everything deleted, the login alone stays, on the edge of the decision: in a step
    cut short and done again too, where a preview finds it, and until the namespace goes."""
    cfg = entry()
    await _older_build_read(cfg)
    await _mined(cfg, "org4", "pr:github.com/org/app#4", namespace="notes")
    await _mined(cfg, "elsewhere", "pr:github.com/team/lib#4")
    await _mined(cfg, "unread", "pr:github.com/org/app#6")
    real, cut = CodeRepo.delete_pr_history, []

    async def cut_after_the_delete(self: Any, org: str, ns: str) -> int:
        deleted = await real(self, org, ns)
        if not cut:
            cut.append(deleted)
            raise ConnectionError("cut after the delete")
        return deleted

    monkeypatch.setattr(CodeRepo, "delete_pr_history", cut_after_the_delete)
    assert (await w.run_pass()).errors == [f"{cfg.label}: ConnectionError: cut after the delete"]
    assert (await w.run_pass()).errors == []
    named = {"org4": ["uid:github:org"], "elsewhere": [], "unread": []}
    assert await _decisions(cfg) == named
    found = await speaker_preview._authors(cfg.org, [cfg.namespace], ["ORG", "ann"], limit=1)
    assert found == {cfg.namespace: ["org"]}

    # The namespace's own edges go, and another namespace's no longer names the person.
    with governance_journal.journalled_by("erasure.request"):
        await saga_steps._step_delete_decision_sources_by_ns(cfg.org, cfg.namespace)
    assert await _decisions(cfg) == {"org4": []}


async def _rolled_back(cfg: RepoConfig, fleet: dict[str, int]) -> None:
    """The sequence of rule 863: this build stopped, the entry's history handed back, then the
    older build started, which reads org/app from the window's start; and this build again."""
    this = dict(fleet)
    ready, why = await source_step.hand_back(cfg, CodeRepo())
    assert not ready and "stop every Loom process" in why
    assert await _titles(cfg) == FORKS_OWN
    fleet.clear()
    ready, what = await source_step.hand_back(cfg, CodeRepo())
    assert ready and "rows of fork/app's PR history deleted" in what
    # Nothing of the fork's is left for the older build to take for org/app's.
    assert not any((await _held(cfg)).values())
    state = await _state(cfg)
    assert state["pr_history_source"] == "org/app"
    assert state.keys() & {"pr_cursor", "gh_items_cursor", "pr_backfill_date"} == set()
    await _older_build_read(cfg)
    fleet.update(this)


async def test_a_rollback_and_the_upgrade_after_it_leave_each_decision_its_author(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry ends with its remote's history alone again, no memory or decision goes, and
    each decision goes with its own author's erasure: that of the remote's 3 too, which has
    left the window by then. A decision no stored row of its repository tells the author of
    (org/app's 3, merged in the same second as the remote's, and one of the remote's 3
    without an author) gets none, and neither person's erasure takes it."""
    from server.memory.api.models_crud import MemoryGetInput, MemorySetInput
    from server.memory.app.handlers import handle_memory_get, handle_memory_set

    cfg = entry()
    assert (await w.run_pass()).errors == []
    by_fork = {"speaker_keys": ("uid:github:fork",)}  # as this build mines it
    await _mined(cfg, "fork3", "pr:github.com/fork/app#3", **by_fork)
    await _mined(cfg, "fork4", "pr:github.com/fork/app#4", **by_fork)
    await _mined(cfg, "fork3unnamed", "pr:github.com/fork/app#3")
    await _rolled_back(cfg, fleet)
    same_second = {"item_time": MERGED["fork/app"][0].merged_at}
    await _mined(cfg, "org3", "pr:github.com/org/app#3", **same_second)
    await _mined(cfg, "org4", "pr:github.com/org/app#4")
    who = {"org": cfg.org, "namespace": cfg.namespace, "agent": "a", "memory_key": "why"}
    await handle_memory_set(MemorySetInput(**who, value="the part size"))
    monkeypatch.setattr(w, "naive_utc_now", lambda: NOW + timedelta(days=14))
    assert (await w.run_pass()).errors == []
    assert await _titles(cfg) == {**FORKS_OWN, "code_pr_history": ["fork/app 4"]}
    assert (await _state(cfg))["pr_history_source"] == "fork/app"
    assert (await handle_memory_get(MemoryGetInput(**who))).value == "the part size"
    fork, org = ["uid:github:fork"], ["uid:github:org"]
    unnamed: dict[str, list[str]] = {"fork3unnamed": [], "org3": []}
    assert await _decisions(cfg) == {**unnamed, "fork3": fork, "fork4": fork, "org4": org}
    await _erase(cfg, "fork")
    assert await _decisions(cfg) == {**unnamed, "org4": org}
    await _erase(cfg, "org")
    assert await _decisions(cfg) == unnamed


async def test_the_step_takes_no_author_from_the_fork_for_a_decision_of_the_original(
    entry: Callable[..., RepoConfig], asked: list[tuple[str, str]], fleet: dict[str, int]
) -> None:
    """Two repositories' 3 merged in one second: moving the remote on from fork/app names the
    author of the fork's 3 and leaves org/app's without one."""
    cfg = entry("fork/app")
    assert (await w.run_pass()).errors == []
    await _mined(cfg, "fork3", "pr:github.com/fork/app#3")
    same_second = {"item_time": MERGED["fork/app"][0].merged_at}
    await _mined(cfg, "org3", "pr:github.com/org/app#3", **same_second)
    assert await _moves_to(cfg, "org/app") == ""
    assert await _decisions(cfg) == {"fork3": ["uid:github:fork"], "org3": []}
    await _erase(cfg, "fork")
    assert await _decisions(cfg) == {"org3": []}


async def test_a_decision_the_worker_mines_names_its_author_from_the_start(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a rollback no row tells of the remote's 4, which has left the window when the step runs again: the edge alone still names its author."""
    from server.code.app import pr_decisions_state
    from server.code.app.index import repo_registry
    from server.code.domain.pr_decisions import PrDecisionsState
    from server.code.workers import pr_decisions
    from server.llm import client as llm_client
    from server.memory.app import speaker_decisions
    from server.settings import Settings
    from tests.integration.test_pr_decision_extract import BODY, _Model

    async def no_refresh(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(pr_decisions, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(settings, "code_pr_decisions_min_chars", 10)
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    model = _Model(llm_client.get_llm_client())
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: model)
    cfg = entry()
    assert (await w.run_pass()).errors == []
    switch = PrDecisionsState(read_back=True, read_back_since=NOW - timedelta(days=30))
    await pr_decisions_state.write_state(cfg.org, cfg.namespace, switch)
    [four] = [p for p in MERGED["fork/app"] if p.number == 4]
    queued = pr_decision_reads.ReadRow(
        org=cfg.org,
        namespace=cfg.namespace,
        pr_number=4,
        body_sha256="1" * 64,
        repo_id="abc1234567",
        title=four.title,
        body=BODY,
        block_claims=(),
        files=(),
        merged_at=four.merged_at,
        author_association="MEMBER",
        forge="github",
        queued_at=naive_utc_now(),
    )
    await pr_decision_reads.enqueue(get_client(), [queued])
    result = await pr_decisions.run_pass()
    assert (result.errors, result.decisions_written) == ([], 1)
    assert list((await _decisions(cfg)).values()) == [["uid:github:fork"]]

    await _rolled_back(cfg, fleet)
    monkeypatch.setattr(w, "naive_utc_now", lambda: NOW + timedelta(days=40))
    assert (await w.run_pass()).errors == []
    assert (await _titles(cfg))["code_pr_history"] == []
    assert list((await _decisions(cfg)).values()) == [["uid:github:fork"]]
    [key] = await _decisions(cfg)

    async def theirs(login: str) -> list[str]:
        # What the erasure's step purges (`step_decisions`). The purge itself needs the
        # sends of a stored memory landed, which no worker of this process does under Postgres.
        found = await speaker_decisions.read_back(
            cfg.org, cfg.namespace, set(), lambda _kind, ident: ident == login
        )
        return [k[4] for k in found]

    assert (await theirs("org"), await theirs("fork")) == ([], [key])


@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("table", ["code_backport_gaps", "code_review_briefs"])
async def test_what_was_made_of_a_history_the_step_replaced_is_not_stored(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    moved: bool,
) -> None:
    """A verdict or a brief of org/app's 5 is still being made when the step runs: from the
    history of the entry's name, or (`moved`) from its remote's, which an operator moves
    meanwhile. Neither table holds it afterwards, and a build begun after the step does
    store."""
    from server.code.app import review_brief
    from server.code.app.index import review_brief_build
    from server.code.workers import backport_gaps as gaps

    cfg = entry()
    if moved:
        assert (await w.run_pass()).errors == []
    else:
        await _older_build_read(cfg)
    await CodeRepo().insert_rows(
        "code_pr_history",
        [
            build_row(
                "code_pr_history",
                org=cfg.org,
                namespace=cfg.namespace,
                pr_number=5,
                title="read before the step",
                merge_commit_sha="a" * 40,
                merged_at=NOW - timedelta(days=1),
                labels=["pr-must-backport"],
            )
        ],
    )
    between: list[Callable[[], Any]] = []

    async def the_step_runs() -> None:
        now = replace(cfg, git_remote="https://github.com/team/app.git") if moved else cfg
        set_registry_repos([now], frozenset())
        assert (await w.run_pass()).errors == []
        assert await _titles(cfg) == ({t: [] for t in FORKS_OWN} if moved else FORKS_OWN)

    async def meanwhile() -> None:
        while between:
            await between.pop()()

    async def verdict(req: Any) -> Any:
        await meanwhile()
        branch = {"namespace": "code-app-1-0", "branch": "1.0", "verdict": "covered"}
        return SimpleNamespace(
            branches=[{**branch, "epistemic": "exact"}],
            fix={},
            causes=[],
            tracker_unavailable=False,
        )

    async def brief(inp: Any, **_: Any) -> dict[str, Any]:
        await meanwhile()
        return {"pr_number": inp.pr_number, "merge_sha": inp.merge_sha, "title": inp.title}

    # No mirror here, which by itself keeps a brief unstored.
    monkeypatch.setattr(review_brief_build, "build_brief", brief)
    monkeypatch.setattr(review_brief_build, "mark_held_back", lambda _payload: [])

    async def make() -> None:
        if table == "code_review_briefs":
            built = await review_brief._build_at(
                CodeRepo(),
                cfg.org,
                cfg.namespace,
                is_open=False,
                pr_number=5,
                sha="",
                store=True,
                history_at_merge=False,
            )
            assert built.payload is not None
            return
        repo = backport_gaps.CodeBackportGapsRepo()
        sibling = replace(cfg, namespace="code-app-1-0", git_branch="1.0")
        result = gaps.BackportGapsResult()
        await gaps.refresh_namespace(
            cfg, [sibling], repo, CodeRepo(), result=result, now=NOW, runner=verdict
        )

    async def stored() -> int:
        briefs = await _rows(cfg, "code_review_briefs")
        return len(await _verdicts(cfg) if table == "code_backport_gaps" else briefs)

    monkeypatch.setattr(settings, "code_backport_gaps_pace_s", 0.0)
    # The release branch's entry holds its remote's history already.
    await CodeRepo().set_state(cfg.org, "code-app-1-0", source_step.STATE_KEY, "fork/app")
    if moved:
        between.append(the_step_runs)
        with contextlib.suppress(source_step.SourceMoved):  # a verdict's pass stops
            await make()
        assert between == [] and await stored() == 0
        return
    # A build that starts before the step stores nothing, whether or not the step ends first.
    held = await stored()
    await make()
    assert await stored() == held
    between.append(the_step_runs)
    await make()
    await meanwhile()
    assert await stored() == 0
    await CodeRepo().insert_rows(
        "code_pr_history",
        [
            build_row(
                "code_pr_history",
                org=cfg.org,
                namespace=cfg.namespace,
                pr_number=5,
                title="fork/app 5",
                merge_commit_sha="f" * 40,
                merged_at=NOW - timedelta(days=1),
                labels=["pr-must-backport"],
            )
        ],
    )
    await make()
    assert await stored() == 1


async def test_a_ledger_row_is_linked_at_the_repository_it_was_read_from(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While an older server holds the step back the ledger holds org/app's 4, and no link
    built from it leads to fork/app's 4; after the step its row is the remote's."""
    from server.code.api.models_history import CodeCatchUpInput
    from server.code.app import bisect_scan, blame
    from server.code.app.catch_up import handle_code_catch_up
    from server.code.domain.index import blame_range as br

    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    cfg = entry()
    await _older_build_read(cfg)
    fleet["older"] = BEFORE
    repo, since = CodeRepo(), NOW - timedelta(days=10)

    async def links(path: str) -> dict[str, list[str]]:
        plan = bisect_scan.ScanPlan(paths=[path], after=since)
        bisected = await bisect_scan._code_history_rows(cfg.org, cfg.namespace, plan, limit=9)
        window = blame.Window(
            from_time=int(since.timestamp()), to_time=int((NOW + timedelta(days=1)).timestamp())
        )
        rows, ok, _ = await blame._ledger_leg(repo, cfg.org, cfg.namespace, [cfg], path, window)
        assert ok
        blamed = br.merge_legs(
            br.Attribution(),
            rows,
            range_len=1,
            branch_points=[],
            repo=cfg.repo,
            git_remote=cfg.git_remote,
            pr_source=cfg.pr_source,
        )
        caught = await handle_code_catch_up(
            CodeCatchUpInput(
                org=cfg.org, namespace=cfg.namespace, path=path, since=since.date().isoformat()
            )
        )
        return {
            "bisect": [r["url"] for r in bisected if r["pr_number"] == 4],
            "blame": [c.url for c in blamed if c.pr_number == 4],
            "catch_up": [p.url for g in caught.groups for p in g.prs if p.pr_number == 4],
        }

    def all_at(url: str) -> dict[str, list[str]]:
        return dict.fromkeys(("bisect", "blame", "catch_up"), [url])

    assert await links("org_4.py") == all_at("https://github.com/org/app/pull/4")
    del fleet["older"]
    assert (await w.run_pass()).errors == []
    assert await links("fork_4.py") == all_at("https://github.com/fork/app/pull/4")


async def _moves_to(cfg: RepoConfig, repo: str) -> str:
    """An operator moves the entry's remote to `repo` and the next pass takes the step: ''
    or why it waits."""
    moved = replace(cfg, git_remote=f"https://github.com/{repo}.git")
    set_registry_repos([moved], frozenset())
    return await source_step.settle(moved, CodeRepo())


async def _sync(cfg: RepoConfig) -> None:
    await w._sync_entry(cfg, CodeRepo(), w.CodePrHistoryResult(), [])


async def _items(cfg: RepoConfig) -> None:
    keep = w.KeepOut(cfg, w.WORKER_ACTOR)
    await w._sync_items(cfg, CodeRepo(), w.CodePrHistoryResult(), keep)


async def _heads(cfg: RepoConfig) -> None:
    await w._fill_pr_heads(cfg, CodeRepo(), w.CodePrHistoryResult())


async def _reviews(cfg: RepoConfig) -> None:
    keep = w.KeepOut(cfg, w.WORKER_ACTOR)
    await w._sync_reviews(cfg, CodeRepo(), cfg.org, cfg.namespace, [4], keep)


async def _walk(cfg: RepoConfig) -> None:
    await w.walk_window(cfg, CodeRepo(), months=1, max_prs=9)


def _command(name: str) -> Callable[[RepoConfig], Any]:
    async def run(_cfg: RepoConfig) -> None:
        from server.cli import code_prs

        args = argparse.Namespace(months=1, max_prs=100, prs=100, pages=5, since="")
        if await getattr(code_prs, f"_backfill_{name}")(args) != 0:
            raise source_step.SourceMoved("the command stopped")

    return run


# Each writer of rows read from the code host, and the read during which the source moves.
WRITERS: dict[str, tuple[Callable[[RepoConfig], Any], str]] = {
    "sync": (_sync, "merged_prs_since"),
    "sync's reviews": (_reviews, "pr_review_comments"),
    "sync's items": (_items, "github_items_since"),
    "sync's heads": (_heads, "pr_head_and_base"),
    "walk": (_walk, "merged_prs_window"),
    "backfill-prs": (_command("prs"), "merged_prs_window"),
    "backfill-reviews": (_command("reviews"), "pr_review_comments"),
    "backfill-items": (_command("items"), "github_items_since"),
    "backfill-assignees": (_command("assignees"), "merged_pr_assignees"),
}


@pytest.fixture
async def settled_entry(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> RepoConfig:
    """An entry that holds the open 7 and the merged 4 of its remote, `fork/app`, with every
    cursor at the window's start; the commands are given it."""
    from server.cli import code_prs

    async def assignees(_repo: str, _t: str, **_k: Any) -> dict[int, list[str]]:
        return {4: ["ann"]}

    async def connected(_ch: Any, _args: Any) -> None:
        return None

    monkeypatch.setattr(github, "merged_pr_assignees", assignees)
    monkeypatch.setattr(code_prs, "connect_code_plane", connected)
    cfg = entry("fork/app")
    monkeypatch.setattr(code_prs, "_repo_cfg", lambda _args: cfg)
    await _holds_4_and_7(cfg)
    return cfg


async def _holds_4_and_7(cfg: RepoConfig) -> None:
    repo, who = CodeRepo(), cfg.remote_repo.partition("/")[0]
    four = _merged(cfg.remote_repo, 4, 1)
    rows = await w.pr_rows(repo, cfg.org, cfg.namespace, [four], repository=cfg.remote_repo)
    await repo.insert_rows("code_pr_history", rows)
    seven = {"number": 7, "is_pr": True, "state": "open", "author": who, "title": "7"}
    await repo.insert_rows(
        "code_gh_items",
        [
            build_row(
                "code_gh_items",
                org=cfg.org,
                namespace=cfg.namespace,
                opened_at=NOW,
                updated_at=OLD_CURSOR,
                **seven,
            )
        ],
    )


async def _holds_nothing(cfg: RepoConfig) -> None:
    assert {t: rows for t, rows in (await _held(cfg)).items() if rows} == {}
    state = await _state(cfg)
    assert state.keys() & {"pr_cursor", "gh_items_cursor", "pr_backfill_date"} == set()
    assert state["pr_history_source"] == "team/app"


@pytest.mark.parametrize("writer", WRITERS)
async def test_a_page_fetched_before_the_source_moved_is_not_stored(
    settled_entry: RepoConfig, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """The step runs while the writer waits for the code host: neither the page of the old
    repository nor the cursor it moves lands in the new one's history."""
    cfg, (write, read) = settled_entry, WRITERS[writer]
    fetch, moves = getattr(github, read), []

    async def move() -> None:
        if not moves:
            moves.append(await _moves_to(cfg, "team/app"))

    async def fetched(*a: Any, **k: Any) -> Any:
        await move()
        return await fetch(*a, **k)

    async def window(*a: Any, **k: Any) -> AsyncIterator[MergedPR]:
        await move()
        async for pr in fetch(*a, **k):
            yield pr

    monkeypatch.setattr(github, read, window if read == "merged_prs_window" else fetched)
    with pytest.raises(source_step.SourceMoved):
        await write(cfg)
    assert moves == [""]
    await _holds_nothing(cfg)


@pytest.mark.parametrize("writer", WRITERS)
async def test_the_source_does_not_move_between_a_writers_check_and_its_last_write(
    settled_entry: RepoConfig, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """The step asks for the history at each of the writer's writes, and waits: it leaves
    nothing of what the writer stored when it runs afterwards."""
    cfg, (write, _) = settled_entry, WRITERS[writer]
    monkeypatch.setattr(source_step, "_WAIT_S", 0.0)
    waits: list[str] = []

    def moving_first(real: Any) -> Any:
        async def write_later(*a: Any, **k: Any) -> Any:
            if source_step.STATE_KEY not in a:
                waits.append(await _moves_to(cfg, "team/app"))
            return await real(*a, **k)

        return write_later

    with monkeypatch.context() as mp:
        mp.setattr(CodeRepo, "insert_rows", moving_first(CodeRepo.insert_rows))
        mp.setattr(CodeRepo, "set_state", moving_first(CodeRepo.set_state))
        await write(cfg)
    assert waits and all("another process holds it" in why for why in waits)
    assert await _moves_to(cfg, "team/app") == ""
    await _holds_nothing(cfg)


@pytest.mark.parametrize("writer", [*WRITERS, "sync, past its first page"])
async def test_a_text_an_erasure_takes_while_a_writer_reads_does_not_come_back(
    settled_entry: RepoConfig, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """The person's keep-out entry is stored and their rows are stripped while the writer
    waits for the code host: no row it stores afterwards holds their words."""
    from server.code.domain.author_text import TEXT_COLUMNS
    from server.erasure.app import speaker_entries
    from server.erasure.store import speaker_code_rows

    # The last one tested the keep-out before the entry was stored, for its merged changes.
    write, read = WRITERS.get(writer, (_sync, "pr_review_comments"))
    cfg = settled_entry
    fetch, entries = getattr(github, read), []

    async def active(_org: str, _ns: str) -> tuple[Any, ...]:
        return tuple(entries)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def erase() -> None:
        if not entries:
            entries.append(_kept_out(cfg.org, "fork", "fork/app"))
            async with source_step.lease(cfg.org, cfg.namespace):
                await speaker_code_rows.strip_text_rows(
                    cfg.org, cfg.namespace, ["fork", "fork/app"]
                )

    async def fetched(*a: Any, **k: Any) -> Any:
        found = await fetch(*a, **k)
        await erase()
        return found

    async def window(*a: Any, **k: Any) -> AsyncIterator[MergedPR]:
        async for pr in fetch(*a, **k):
            yield pr
        await erase()

    monkeypatch.setattr(speaker_entries, "active_entries", active)
    monkeypatch.setattr(suppression.audit, "emit_many", nothing)
    monkeypatch.setattr(github, read, window if read == "merged_prs_window" else fetched)
    await write(cfg)
    assert entries
    for table in ("code_pr_history", "code_gh_items", "code_pr_reviews"):
        for row in await _rows(cfg, table):
            assert not any(row[c] for c in TEXT_COLUMNS[table]), (table, row)


@pytest.mark.parametrize("table", ["code_backport_gaps", "code_review_briefs"])
async def test_a_brief_or_a_verdict_holds_the_source_while_it_is_stored(
    settled_entry: RepoConfig, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    """The step starts at the write itself, after the writer's last check."""
    from server.code.app.index import review_brief_build
    from server.code.workers import backport_gaps as gaps

    cfg, waits = settled_entry, []
    monkeypatch.setattr(source_step, "_WAIT_S", 0.0)
    owner = CodeRepo if table == "code_review_briefs" else backport_gaps.CodeBackportGapsRepo
    real = owner.insert_rows

    async def insert(*a: Any, **k: Any) -> Any:
        waits.append(await _moves_to(cfg, "team/app"))
        return await real(*a, **k)

    monkeypatch.setattr(owner, "insert_rows", insert)
    if table == "code_review_briefs":
        row = build_row(
            table, org=cfg.org, namespace=cfg.namespace, pr_number=4, merge_sha="f" * 40
        )
        await review_brief_build.store_brief(CodeRepo(), cfg.org, cfg.namespace, row, "fork/app")
    else:
        branch = {"namespace": "b", "branch": "1.0", "verdict": "covered", "epistemic": "exact"}

        async def fixes(*_a: Any, **_k: Any) -> dict[int, dict[str, Any]]:
            return {4: {"labels": ["pr-must-backport"], "title": "4", "merged_at": NOW}}

        async def verdict(_req: Any) -> Any:
            return SimpleNamespace(branches=[branch], fix={}, causes=[], tracker_unavailable=False)

        monkeypatch.setattr(gaps, "collect_fixes", fixes)
        sibling = replace(cfg, namespace="b", git_branch="1.0")
        await CodeRepo().set_state(cfg.org, "b", source_step.STATE_KEY, "fork/app")
        await gaps.refresh_namespace(
            cfg,
            [sibling],
            backport_gaps.CodeBackportGapsRepo(),
            CodeRepo(),
            result=gaps.BackportGapsResult(),
            now=NOW,
            runner=verdict,
        )
    assert len(waits) == 1 and "another process holds it" in waits[0]
    assert await _moves_to(cfg, "team/app") == ""
    assert await _rows(cfg, "code_review_briefs") == [] and await _verdicts(cfg) == {}


async def test_the_step_waits_for_the_worker_that_mines_the_trunk(
    settled_entry: RepoConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision mined meanwhile would miss its author, and a mark of its queued row would
    bring the row back."""
    from server.code.app import pr_decisions_state
    from server.code.domain.pr_decisions import PrDecisionsState
    from server.code.workers import pr_decisions

    cfg, waits = settled_entry, []
    await _older_build_read(cfg, "fork/app")  # its 4 is queued
    monkeypatch.setattr(source_step, "_WAIT_S", 0.0)
    monkeypatch.setattr(settings, "code_pr_decisions_min_chars", 1)
    monkeypatch.setattr(pr_decisions_state, "model_ok", lambda: True)
    monkeypatch.setattr(type(settings), "llm_disabled", lambda self: False)
    monkeypatch.setattr(pr_decisions, "_over_cap", _never)

    async def read_one(_cfg: Any, _row: Any, _lease: Any, _result: Any) -> None:
        waits.append(await _moves_to(cfg, "team/app"))

    monkeypatch.setattr(pr_decisions, "_read_one", read_one)
    switch = PrDecisionsState(read_back=True, read_back_since=NOW - timedelta(days=30))
    await pr_decisions._trunk(cfg, switch, pr_decisions._pass_budget(), pr_decisions.PassResult())
    assert len(waits) == 1 and "another process holds it" in waits[0]
    assert len(await _rows(cfg, "code_pr_decision_reads")) == 1
    assert await _moves_to(cfg, "team/app") == ""
    assert await _rows(cfg, "code_pr_decision_reads") == []


def _kept_out(org: str, *logins: str) -> SuppressionEntry:
    uids = frozenset(person_hash(org, "uid", f"github:{login}") for login in logins)
    return SuppressionEntry(
        entry_id="sx_1",
        erasure_id="er_1",
        reference="",
        person=HashedPerson(org, frozenset(), frozenset(), frozenset(), uids=uids),
        retitle_later=False,
        retitled=frozenset(),
        selected={},
        kept_titles=frozenset(),
        decision_reach=None,
        include_naming_decisions=None,
        state="active",
    )


async def _never(*_a: Any) -> bool:
    return False


@pytest.mark.parametrize("reader", ["bisect", "blame", "catch_up", "preview"])
async def test_a_reader_pairs_no_repository_with_anothers_rows(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
) -> None:
    """The remote moves from org/app to fork/app, and fork/app's 4 is read, just before the
    reader's rows are: both of its parts are fork/app's."""
    from server.code.api.models_history import CodeCatchUpInput
    from server.code.app import bisect_scan, blame, person_rows
    from server.code.app.catch_up import handle_code_catch_up

    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    cfg = entry(remote="https://github.com/org/app.git")
    both = [replace(_merged("org/app", 4, 3), files=["both.py"])]
    repo, since = CodeRepo(), NOW - timedelta(days=10)
    key = {"org": cfg.org, "ns": cfg.namespace}
    await repo.insert_rows(
        "code_pr_history", await w.pr_rows(repo, *key.values(), both, repository="")
    )
    moves: list[str] = []

    def moving_first(real: Any) -> Any:
        async def read(*a: Any, **k: Any) -> Any:
            if not moves:
                moves.append(await _moves_to(cfg, "fork/app"))
                theirs = [replace(_merged("fork/app", 4, 1), files=["both.py"])]
                rows = await w.pr_rows(repo, *key.values(), theirs, repository="")
                await repo.insert_rows("code_pr_history", rows)
            return await real(*a, **k)

        return read

    for name in (
        "prs_touching_in_window",
        "pr_history_in_window",
        "prs_merged_after",
        "rows_by_author",
    ):
        monkeypatch.setattr(CodeRepo, name, moving_first(getattr(CodeRepo, name)))

    async def bisected() -> list[tuple[str, str]]:
        plan = bisect_scan.ScanPlan(paths=["both.py"], after=since)
        rows = await bisect_scan._code_history_rows(cfg.org, cfg.namespace, plan, limit=9)
        return [(r["title"], r["url"]) for r in rows]

    async def blamed() -> list[tuple[str, str]]:
        window = blame.Window(
            from_time=int(since.timestamp()), to_time=int((NOW + timedelta(days=1)).timestamp())
        )
        rows, _, _ = await blame._ledger_leg(repo, cfg.org, cfg.namespace, [cfg], "both.py", window)
        return [(r["title"], r["git_remote"].removesuffix(".git") + "/pull/4") for r in rows]

    async def caught() -> list[tuple[str, str]]:
        out = await handle_code_catch_up(
            CodeCatchUpInput(
                org=cfg.org, namespace=cfg.namespace, path="both.py", since=since.date().isoformat()
            )
        )
        return [(p.title, p.url) for g in out.groups for p in g.prs]

    async def person(logins: list[str]) -> list[tuple[str, str]]:
        async def of(repository: str) -> list[tuple[str, str]]:
            found, _ = await person_rows.rows_of(cfg.org, cfg.namespace, logins, limit=9)
            return [
                (f"{repository} {r['number']}", f"https://github.com/{repository}/pull/4")
                for r in found
            ]

        return await person_rows.of_history(cfg.org, cfg.namespace, of)

    read = {
        "bisect": bisected,
        "blame": blamed,
        "catch_up": caught,
        "preview": lambda: person(["fork"]),
    }[reader]
    assert await read() == [("fork/app 4", "https://github.com/fork/app/pull/4")]
    assert moves == [""]


@pytest.mark.parametrize("moved", [False, True])
async def test_a_pull_request_is_listed_with_no_run_of_another_repositorys_number(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    moved: bool,
) -> None:
    """A run names 4 of one repository; the ledger's 4 is the other's, while the step waits or
    since the remote `moved` after the caller was authorized for the first."""
    from server.code.api.models_history import CodeCatchUpInput
    from server.code.app.catch_up import handle_code_catch_up

    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    remote = "org/app" if moved else "fork/app"
    cfg = entry(remote=f"https://github.com/{remote}.git")
    await _ledger(cfg, replace(_merged("org/app", 4, 3), files=["both.py"]))
    asked_of: list[str] = []
    real, moves = CodeRepo.prs_merged_after, []

    async def linked(_org: str, repo_id: str, **_k: Any) -> LinkedViews:
        asked_of.append(repo_id)
        return LinkedViews({}, 0, ())

    async def moving_first(*a: Any, **k: Any) -> Any:
        if moved and not moves:
            moves.append(await _moves_to(cfg, "fork/app"))
            await _ledger(cfg, replace(_merged("fork/app", 4, 1), files=["both.py"]))
        return await real(*a, **k)

    monkeypatch.setattr(run_links, "linked_runs", linked)
    monkeypatch.setattr(CodeRepo, "prs_merged_after", moving_first)
    since = (NOW - timedelta(days=10)).date().isoformat()
    out = await handle_code_catch_up(
        CodeCatchUpInput(org=cfg.org, namespace=cfg.namespace, path="both.py", since=since)
    )
    assert [p.title for g in out.groups for p in g.prs] == ["fork/app 4" if moved else "org/app 4"]
    assert asked_of[-1:] == [""] and "runs_unread" in out.causes
    if not moved:  # the code answers that take a namespace
        assert await run_links.linked_runs_in(
            cfg.org, cfg.namespace, [4], op="code.history"
        ) == LinkedViews({}, 0, ())
        assert asked_of == [""]


async def test_a_draft_is_checked_against_its_own_repositorys_history_alone(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
) -> None:
    """While the step waits, the ledger's 4 closes org/app's issue 120, not the fork's."""
    from server.code.api.models_review import CodePrCheckInput
    from server.code.app.pr_check import handle_code_pr_check

    cfg = entry()
    title = "Fix quota counter"
    four = replace(_merged("org/app", 4, 3), title=title, body="Fixes #120")
    await _ledger(cfg, four)
    draft = CodePrCheckInput(
        org=cfg.org, namespace=cfg.namespace, title=title, body="Fixes fork/app#120"
    )
    fleet["older"] = BEFORE
    await w.run_pass()
    out = await handle_code_pr_check(draft)
    assert (out.verdict, out.epistemic, out.items) == ("none", "unavailable", [])
    assert list(out.legs) == ["history"]
    del fleet["older"]
    assert (await w.run_pass()).errors == []
    await _ledger(cfg, replace(_merged("fork/app", 8, 1), title=title, body="Fixes #120"))
    out = await handle_code_pr_check(draft)
    assert (out.verdict, [i["pr_number"] for i in out.items][:1]) == ("duplicate_of", [8])


@pytest.mark.parametrize("late", [False, True])
async def test_a_catch_up_position_is_of_one_repository(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    late: bool,
) -> None:
    """A position remembered in org/app's pull requests, or whose row is written only once
    the source moved (`late`), skips none of fork/app's; back at org/app it stands."""
    from server.code.api.models_history import CodeCatchUpInput
    from server.code.app import catch_up

    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _version: True)
    cfg = entry(remote="https://github.com/org/app.git")
    repo = CodeRepo()

    async def hold(source: str, number: int, days: int) -> None:
        pr = replace(_merged(source, number, days), files=["src/a.py"])
        rows = await w.pr_rows(repo, cfg.org, cfg.namespace, [pr], repository=source)
        await repo.insert_rows("code_pr_history", rows)

    async def read(**k: Any) -> Any:
        return await catch_up.handle_code_catch_up(
            CodeCatchUpInput(org=cfg.org, namespace=cfg.namespace, prefix="src/", since="last", **k)
        )

    def titles(out: Any) -> list[str]:
        return [p.title for g in out.groups for p in g.prs]

    await hold("org/app", 10, 1)
    served: list[Callable[[], Any]] = []

    async def once_served(remember: Callable[[], Any]) -> None:
        served.append(remember)

    with monkeypatch.context() as mp:
        mp.setattr(catch_up, "once_served", once_served)
        assert titles(await read(remember=True)) == ["org/app 10"]
    if not late:
        await served.pop()()
        assert (await read()).since_resolved == "receipt"
    assert await _moves_to(cfg, "fork/app") == ""
    await hold("fork/app", 4, 2)
    while served:
        await served.pop()()
    first = await read(remember=True)
    assert (first.since_resolved, titles(first)) == ("default", ["fork/app 4"])
    assert (await read()).since_resolved == "receipt"
    assert await _moves_to(cfg, "org/app") == ""
    await hold("org/app", 11, 0)
    again = await read()
    assert (again.since_resolved, titles(again)) == ("receipt", ["org/app 11"])


def _run(cfg: RepoConfig, run_id: str, branch: str = "") -> RunRef:
    return RunRef(
        org=cfg.org,
        namespace="runs",
        run_id=run_id,
        agent="a",
        user_id="u",
        session_id=run_id,
        actor="",
        client="",
        presence="on",
        repo_id=run_links.repo_id_of_entry(cfg),
        repo_name="app",
        branch=branch,
    )


async def _links(cfg: RepoConfig) -> dict[str, tuple[int, str, str, bool]]:
    """Run -> the PR, state, source and merge fact of its one link of `cfg`'s repository."""
    rows = await get_client().query_all(
        "SELECT run_id, pr_number, state, source, merged FROM loom.code_run_links FINAL"
        " WHERE org = {org:String} AND repo_id = {r:String} AND state != 'moved'",
        {"org": cfg.org, "r": run_links.repo_id_of_entry(cfg)},
    )
    return {r["run_id"]: (r["pr_number"], r["state"], r["source"], bool(r["merged"])) for r in rows}


@pytest.fixture
def runs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every run id a trailer names is a run of the namespace `runs`."""

    async def sessions(_org: str, run_id: str) -> list[RunSession]:
        return [RunSession("runs", run_id, NOW, None, "a", "u")]

    monkeypatch.setattr(run_links, "run_sessions", sessions)


async def _ledger(cfg: RepoConfig, *prs: MergedPR) -> None:
    rows = await w.pr_rows(CodeRepo(), cfg.org, cfg.namespace, list(prs), repository=cfg.repo)
    await CodeRepo().insert_rows("code_pr_history", rows)


async def _resolve(cfg: RepoConfig, monkeypatch: pytest.MonkeyPatch, *, older: bool) -> None:
    """The resolver's turn on `cfg`; an older build's held nothing."""
    result = w.CodePrHistoryResult()
    with monkeypatch.context() as mp:
        if older:
            mp.setattr(source_step, "held", lambda *_a: contextlib.nullcontext())
        mp.setattr(run_links, "trunk_namespace_of", lambda _o, _n: cfg.namespace)
        await run_links.resolve_pending(cfg, CodeRepo(), result)
    assert result.errors == []


async def test_the_step_takes_back_what_an_older_build_told_the_runs(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    runs: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older build linked runs of the remote's repository by org/app's pull requests:
    merged ones, an open one by its head, and one whose ledger row never came. Its markers go
    and its commits wait, on a host whose clock is behind too; a second entry's marker stays,
    its commit is linked again by its next pass, and so does what a run said itself."""
    cfg, other = entry(), entry("fork/app")
    await _older_build_read(cfg)
    four = replace(_merged("org/app", 4, 3), head_ref="fix", body="Loom-Run: told\nLoom-Run: both")
    await _ledger(cfg, four)
    own = replace(_merged("fork/app", 3, 200), body="Loom-Run: own")  # past the window
    await _ledger(other, own)
    for of, n in ((cfg, 9), (other, 8)):
        fields = {"org": of.org, "namespace": of.namespace, "number": n, "is_pr": True}
        times = {"opened_at": NOW, "updated_at": NOW}
        item = build_row("code_gh_items", **fields, **times, state="open", head_sha=f"{n}" * 40)
        await CodeRepo().insert_rows("code_gh_items", [item])

    ago = NOW - timedelta(days=4)
    for run_id, sha, branch in (("pushed", "c", "fix"), ("open", "9", "")):
        commit = run_links.CommitRef(sha * 40, branch, "s", ago)
        assert await run_links.record(_run(cfg, run_id, branch), [commit], None) == 1
    # Reported longer ago than the resolver reads, and linked at the time.
    old = {"sha": "8" * 40, "branch": "", "recorded_at": NOW - timedelta(days=90)}
    shapes = (
        {"pr_number": 0, "state": "moved", "source": ""},
        {"pr_number": 8, "state": "linked", "source": "sha", "resolved_at": NOW},
    )
    await run_links.store.insert_links(
        get_client(),
        [
            run_links._link(
                _run(cfg, "own open"), **old, **s, source_class="asserted", version=time.time_ns()
            )
            for s in shapes
        ],
    )
    for of in (cfg, other):
        await _resolve(of, monkeypatch, older=True)
    cut = replace(_merged("org/app", 6, 3), body="Loom-Run: cut")
    with monkeypatch.context() as mp:  # which names the entry on its markers
        mp.setattr(RepoConfig, "remote_repo", property(lambda self: self.repo))
        await run_links.record_trailers(cfg, [four, cut])
        await run_links.record_trailers(other, [own])
    own_word = {"pr_number": 4, "state": "linked", "source": "explicit", "sha": "", "branch": ""}
    facts = {"merged": True, "merge_sha": "a" * 40, "merged_at": four.merged_at}
    clock = {"recorded_at": four.merged_at, "version": time.time_ns()}
    both = run_links._link(_run(cfg, "both"), **own_word, **facts, **clock, source_class="asserted")
    await run_links.store.insert_links(get_client(), [both])  # as an older build copied them
    kept = {"own": (3, "linked", "trailer", True)}
    linked_open = {"own open": (8, "linked", "sha", False)}
    assert await _links(cfg) == {
        **kept,
        **linked_open,
        "both": (4, "linked", "explicit", True),
        "told": (4, "linked", "trailer", True),
        "cut": (6, "linked", "trailer", True),
        "pushed": (4, "linked", "branch", True),
        "open": (9, "linked", "sha", False),
    }

    real = time.time_ns
    with monkeypatch.context() as mp:
        mp.setattr(run_links.time, "time_ns", lambda: real() - 120 * 10**9)
        assert await source_step.settle(cfg, CodeRepo()) == ""
    waiting = (0, "pending", "", False)
    said = {**kept, "both": (4, "linked", "explicit", False), "pushed": waiting, "open": waiting}
    assert await _links(cfg) == {**said, "own open": waiting}
    await _resolve(other, monkeypatch, older=False)
    assert await _links(cfg) == {**said, **linked_open}
    # fork/app's own 4 names the run in turn: its marker is written.
    await run_links.record_trailers(cfg, [replace(MERGED["fork/app"][1], body="Loom-Run: told")])
    assert (await _links(cfg))["told"] == (4, "linked", "trailer", True)


async def test_taking_links_back_cut_short_loses_no_commit(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step stops after each of its first statements on the links, and is done again."""
    cfg = entry()
    await _older_build_read(cfg)
    four = replace(_merged("org/app", 4, 3), head_ref="fix")
    await _ledger(cfg, four)
    commit = run_links.CommitRef("c" * 40, "fix", "s", NOW - timedelta(days=4))
    await run_links.record(_run(cfg, "pushed", "fix"), [commit], None)
    await _resolve(cfg, monkeypatch, older=True)
    assert await _links(cfg) == {"pushed": (4, "linked", "branch", True)}
    real, left = type(get_client()).execute, [2, 1, 0]

    async def cut(self: Any, sql: str, *a: Any, **k: Any) -> Any:
        if "loom.code_run_links" in sql and left:
            if left[-1] == 0:
                left.pop()
                raise ConnectionError("cut")
            left[-1] -= 1
        return await real(self, sql, *a, **k)

    monkeypatch.setattr(type(get_client()), "execute", cut)
    while left:
        with pytest.raises(ConnectionError):
            await source_step.settle(cfg, CodeRepo())
    assert await source_step.settle(cfg, CodeRepo()) == ""
    assert await _links(cfg) == {"pushed": (0, "pending", "", False)}


async def test_a_resolver_that_read_another_repositorys_marker_links_nothing_by_it(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    runs: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The settled entry's resolver has read its evidence when the other entry's step takes
    the marker back that org/app's 4 gave the run."""
    cfg, other = entry(), entry("fork/app")
    await _older_build_read(cfg)
    four = replace(_merged("org/app", 4, 3), body="Loom-Run: told")
    with monkeypatch.context() as mp:
        mp.setattr(RepoConfig, "remote_repo", property(lambda self: self.repo))
        await run_links.record_trailers(cfg, [four])
    commit = run_links.CommitRef("c" * 40, "", "s", NOW - timedelta(days=4))
    await run_links.record(_run(cfg, "told"), [commit], None)
    real, steps = run_links._evidence, []

    async def step_after(*a: Any) -> Any:
        found = await real(*a)
        steps.append(await source_step.settle(cfg, CodeRepo()))
        return found

    monkeypatch.setattr(run_links, "_evidence", step_after)
    await _resolve(other, monkeypatch, older=False)
    assert steps == [""]
    assert await _links(cfg) == {"told": (0, "pending", "", False)}


async def test_a_run_that_names_a_pr_meanwhile_brings_no_merge_facts_back(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    runs: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step runs between the read of the run's trailer marker and the write of the
    explicit one that replaces it."""
    cfg = entry()
    await _older_build_read(cfg)
    four = replace(_merged("org/app", 4, 3), body="Loom-Run: both")
    await run_links.record_trailers(cfg, [four])
    real = run_links.store.link_set

    async def step_after(*a: Any, **k: Any) -> Any:
        stored = await real(*a, **k)
        assert [r["source"] for r in stored] == ["trailer"]
        assert await source_step.settle(cfg, CodeRepo()) == ""
        return stored

    monkeypatch.setattr(run_links.store, "link_set", step_after)
    await run_links.record(_run(cfg, "both"), [], 4)
    assert await _links(cfg) == {"both": (4, "linked", "explicit", False)}


async def test_a_walk_that_outlived_its_configuration_does_not_switch_back(
    settled_entry: RepoConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass read fork/app and kept the entry for its walk; the remote moved to team/app
    before the walk began. Nor does a server whose registry snapshot is older switch it."""
    cfg, walkable = settled_entry, []
    await w._sync_entry(cfg, CodeRepo(), w.CodePrHistoryResult(), walkable)
    assert walkable == [cfg]
    assert await _moves_to(cfg, "team/app") == ""
    row = {"org": cfg.org, "namespace": cfg.namespace, "number": 1, "title": "team/app 1"}
    row |= {"opened_at": NOW, "updated_at": NOW}
    await CodeRepo().insert_rows("code_gh_items", [build_row("code_gh_items", **row)])

    result = w.CodePrHistoryResult()
    await w._backfill_windows(walkable, CodeRepo(), w._pass_budget(), result)
    assert "its remote has changed" in result.note

    [moved] = registry_repos()
    set_registry_repos([cfg], frozenset())

    async def read_registry() -> bool:
        set_registry_repos([moved], frozenset())
        return True

    monkeypatch.setattr(repo_registry, "read_registry", read_registry)
    assert "its remote has changed" in await source_step.settle(cfg, CodeRepo())
    assert (await _titles(cfg))["code_gh_items"] == ["team/app 1"]
    assert (await _state(cfg))["pr_history_source"] == "team/app"


async def test_a_backport_verdict_goes_with_either_history(
    settled_entry: RepoConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verdict is made of the trunk's history and its release branch's: the step of the
    branch deletes it, and one computed while the branch's source moved is not stored."""
    from server.code.workers import backport_gaps as gaps

    cfg = settled_entry
    release = replace(cfg, namespace=f"{cfg.namespace}-1-0", git_branch="1.0")
    await CodeRepo().set_state(cfg.org, release.namespace, source_step.STATE_KEY, "fork/app")
    moves: list[str] = []

    async def fixes(*_a: Any, **_k: Any) -> dict[int, dict[str, Any]]:
        return {4: {"labels": ["pr-must-backport"], "title": "4", "merged_at": NOW}}

    async def verdict(_req: Any) -> Any:
        if moves:
            assert await _moves_to(release, moves.pop()) == ""
        row = {"namespace": release.namespace, "branch": "1.0", "verdict": "covered"}
        branches = [row | {"epistemic": "exact"}]
        return SimpleNamespace(branches=branches, fix={}, causes=[], tracker_unavailable=False)

    monkeypatch.setattr(gaps, "collect_fixes", fixes)

    async def refresh(branch: RepoConfig) -> None:
        store = backport_gaps.CodeBackportGapsRepo()
        out = gaps.BackportGapsResult()
        await gaps.refresh_namespace(
            cfg, [branch], store, CodeRepo(), result=out, now=NOW, runner=verdict
        )

    await refresh(release)
    assert (await _verdicts(cfg))[4].settled
    assert await _moves_to(release, "team/app") == ""
    assert await _verdicts(cfg) == {}

    moves.append("late/app")
    with pytest.raises(source_step.SourceMoved):
        await refresh(replace(release, git_remote="https://github.com/team/app.git"))
    assert moves == [] and await _verdicts(cfg) == {}
