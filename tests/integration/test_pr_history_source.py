"""An entry named after another GitHub repository than its remote, across the upgrade to the
build that reads by the remote, on a real store: what it holds of the other repository goes
before its first read, once, and only once no older server is live; nothing else goes
(`server.code.app.pr_history_source`, rule 824 of docs/architecture/rolling-upgrades.md).

The pass runs in this process against a fake GitHub that holds two repositories, `org/app`
and its fork `fork/app`, which share the number 7. The rows an older build left are written
as it wrote them.
"""

from __future__ import annotations

import argparse
import json
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients import github
from server.clients.github import GhItem, MergedPR, ReviewComment
from server.code.domain.index.repos import RepoConfig, set_registry_repos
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
from server.erasure.domain.speaker_match import HashedPerson
from server.erasure.store import pg_ledger
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import decision_sources
from server.settings import settings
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
async def entry() -> AsyncIterator[Callable[..., RepoConfig]]:
    """Adds an entry of a fresh org, read from GitHub unless its fields say otherwise."""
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
        if "DELETE FROM loom.code_" in sql and "code_index_state" not in sql:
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


async def _mined(cfg: RepoConfig, key: str, citation: str, namespace: str = "") -> None:
    """A live decision read back from the PR `citation` names, as its lineage edge holds it,
    naming no author."""
    await decision_sources.write_edges(
        [
            LineageEdge(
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
        ]
    )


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


async def _rolled_back(cfg: RepoConfig) -> None:
    """An older build read org/app on top of the remote's history, and the operator deleted
    the entry's record (the statement rule 824 gives)."""
    await _older_build_read(cfg)
    assert await _titles(cfg) != FORKS_OWN
    with governance_journal.not_journalled("code.pr_history_source"):
        await get_client().execute(
            "DELETE FROM loom.code_index_state WHERE org = {org:String}"
            " AND namespace = {ns:String} AND state_key = 'pr_history_source'"
            " SETTINGS lightweight_deletes_sync = 2",
            params={"org": cfg.org, "ns": cfg.namespace},
        )


async def test_after_a_rollback_deleting_the_record_takes_the_step_again(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry ends with its remote's history alone again, no memory or decision goes, and
    each decision is still found by its own author's erasure: the one of the remote's 3 too,
    which has left the window by then. A decision of org/app's 3, which no row was ever
    held of, does not take the author of the remote's 3."""
    from server.memory.api.models_crud import MemoryGetInput, MemorySetInput
    from server.memory.app.handlers import handle_memory_get, handle_memory_set

    cfg = entry()
    assert (await w.run_pass()).errors == []
    await _mined(cfg, "fork3", "pr:github.com/fork/app#3")
    await _mined(cfg, "fork4", "pr:github.com/fork/app#4")
    await _rolled_back(cfg)
    await _mined(cfg, "org3", "pr:github.com/org/app#3")
    await _mined(cfg, "org4", "pr:github.com/org/app#4")
    who = {"org": cfg.org, "namespace": cfg.namespace, "agent": "a", "memory_key": "why"}
    await handle_memory_set(MemorySetInput(**who, value="the part size"))
    monkeypatch.setattr(w, "naive_utc_now", lambda: NOW + timedelta(days=14))
    assert (await w.run_pass()).errors == []
    assert await _titles(cfg) == {**FORKS_OWN, "code_pr_history": ["fork/app 4"]}
    assert (await _state(cfg))["pr_history_source"] == "fork/app"
    assert (await handle_memory_get(MemoryGetInput(**who))).value == "the part size"
    named = await _decisions(cfg)
    assert sorted(named) == ["fork3", "fork4", "org3", "org4"]
    assert (named["fork3"], named["org3"]) == (["uid:github:fork"], [])
    assert named["org4"] == ["uid:github:org"]
    await _erase(cfg, "fork")
    assert sorted(await _decisions(cfg)) == ["org3", "org4"]


async def test_a_decision_the_worker_mines_names_its_author_from_the_start(
    entry: Callable[..., RepoConfig],
    asked: list[tuple[str, str]],
    fleet: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a rollback an older build's 4 replaces the remote's row of 4, and the remote's 4
    has left the window when the step runs again: the edge alone still names its author."""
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

    await _rolled_back(cfg)
    await get_client().execute("OPTIMIZE TABLE loom.code_pr_history FINAL")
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
    if moved:
        between.append(the_step_runs)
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
