"""Whose decision a person's erasure takes by a pull request's number, on a real store
(`speaker_saga.step_decisions`, `speaker_decisions.read_back`).

An entry named after another repository than its remote can hold rows of both: the other
one's from a build that read by the name, and its remote's. Two pull requests of one number
are then told apart by when they merged.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

import pytest

from server.clients.github import MergedPR
from server.code.domain.index.repos import RepoConfig, set_registry_repos
from server.code.store.index import CodeRepo
from server.code.workers.pr_history import pr_rows
from server.core import pg
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.erasure.app import speaker_saga
from server.erasure.domain import scopes
from server.erasure.domain.speaker_match import HashedPerson
from server.erasure.store import pg_ledger
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge
from server.memory.store import decision_sources
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NOW = naive_utc_now().replace(microsecond=0)
ORGS, FORKS = NOW - timedelta(days=30), NOW - timedelta(days=1)  # when each repository's merged


async def _store(cfg: RepoConfig, author: str, merged: datetime, number: int) -> None:
    pr = MergedPR(number, "t", author, [], "a" * 40, merged, merged, files=["a.py"])
    repo = CodeRepo()
    rows = await pr_rows(repo, cfg.org, cfg.namespace, [pr], repository=cfg.remote_repo)
    await repo.insert_rows("code_pr_history", rows)


async def _mined(
    cfg: RepoConfig, key: str, number: int, merged: datetime | None, repo: str = "fork/app"
) -> None:
    """A live decision read back from `repo`'s pull request `number`."""
    edge = LineageEdge(
        org=cfg.org,
        key=(cfg.namespace, EXTRACTOR_AGENT, "-", "-", key),
        doc_namespace=cfg.namespace,
        source_uri=f"pr:github.com/{repo}#{number}",
        memory_id=str(uuid.uuid4()),
        section="",
        doc_revision=0,
        origin="document",
        item_type="pr_description",
        item_time=merged,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
    )
    await decision_sources.write_edges([edge])


async def _decisions(cfg: RepoConfig) -> set[str]:
    rows = await get_client().query_all(
        "SELECT memory_key FROM loom.decision_sources FINAL"
        " WHERE org = {org:String} AND doc_namespace = {ns:String} AND state != 'deleted'",
        {"org": cfg.org, "ns": cfg.namespace},
    )
    return {r["memory_key"] for r in rows}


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


async def test_an_erasure_leaves_the_decision_of_another_repositorys_pull_request() -> None:
    await get_client().connect()
    cfg = RepoConfig(
        org=unique_org("readback"),
        namespace=f"code-app-{uuid.uuid4().hex[:6]}",
        repo="org/app",
        git_dir="",
        git_remote="https://github.com/fork/app.git",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    try:
        # org/app's 4 was replaced by the fork's, a version ago; its 5 never was.
        await _store(cfg, "ann", ORGS, 4)
        await _store(cfg, "ann", ORGS, 5)
        await _store(cfg, "ben", FORKS, 4)
        await _mined(cfg, "ann-4", 4, ORGS, "org/app")
        await _mined(cfg, "ben-4", 4, FORKS)
        await _mined(cfg, "ben-5", 5, FORKS)
        await _mined(cfg, "undated-5", 5, None)
        await _erase(cfg, "ann")
        assert await _decisions(cfg) == {"ben-4", "ben-5"}
        await _erase(cfg, "ben")
        assert await _decisions(cfg) == {"ben-5"}
    finally:
        set_registry_repos([], frozenset())
