"""Build-history reads: the CI runs that built a commit, and the bases CI
built on after a moment.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from server.settings import settings
from server.tracker.domain import store_loom
from server.tracker.domain.errors import NotProvided, TrackerUnavailable
from server.tracker.store.source.base import SourceBase


class BuildReads(SourceBase):
    """The build-history view's readers."""

    async def _build_scope(self, repo: str) -> tuple[str, str]:
        """The visible build view and the repository as the bound store spells it."""
        await self._admit()
        cfg = self._cfg()
        repo = store_loom.spelled(cfg.store_spec, repo)
        if not repo or repo not in cfg.repos:
            raise TrackerUnavailable("the tracker does not cover the code repository")
        table = "version_history_private" if cfg.restricted else "version_history"
        if cfg.restricted and repo not in cfg.aud_containers:
            raise self._unreached(table, [f"audience:{table}"])
        report = self._report()
        if report is None or not report.provides(table) or not report.has_column(table, "repo"):
            raise NotProvided([f"{table}.repo"])
        return table, repo

    @staticmethod
    def _builds_budget() -> int:
        """Budget of a build-history read: the view proxies a remote table
        (one more network hop), so it gets the text-index budget, not the
        keyed-read one."""
        return int(settings.tracker_live_text_budget_ms)

    async def builds_naming(
        self, org: str, ns: str, sha: str, pr_number: int = 0, *, repo: str
    ) -> list[dict[str, Any]]:
        """`version_history` rows that name `sha` — as the built commit or
        as a parent of the synthetic merge CI built — or that are the PR's
        own head builds (`pull_request_number`), oldest first, ≤ 64. One
        keyed read on two low-cardinality columns."""
        sha = str(sha or "").strip().lower()
        pr = int(pr_number or 0)
        if not sha and not pr:
            return []
        table, repo = await self._build_scope(repo)
        # an abbreviated sha is matched by prefix; a full one by equality
        clauses: list[str] = []
        if sha:
            clauses.append(
                "startsWith(commit_sha, {sha:String})"
                " OR arrayExists(p -> startsWith(p, {sha:String}), parent_commits_sha)"
            )
        if pr:
            clauses.append("pull_request_number = {pr:UInt32}")
        sql = f"""
            SELECT check_start_time, pull_request_number, commit_sha, parent_commits_sha,
                   version, docker_tag, git_ref, minor_version
            FROM {self.db}.{table}
            WHERE repo = {{repo:String}} AND ({" OR ".join(clauses)})
            ORDER BY check_start_time
            LIMIT 64
        """
        return await self._rows(
            "builds_naming",
            sql,
            {"repo": repo, "sha": sha, "pr": pr},
            cache_key=[repo, sha, pr],
            budget_ms=self._builds_budget(),
        )

    async def builds_after(
        self, org: str, ns: str, since: datetime, hours: int = 72, *, repo: str
    ) -> list[dict[str, Any]]:
        """The distinct base commits CI built on in the `hours` after
        `since`, earliest first, each with its first run's facts and its
        run count (≤ 64 bases). `parent_commits_sha[1]` is the base branch
        head of the synthetic merge; one range read on the view's sort key."""
        table, repo = await self._build_scope(repo)
        until = since + timedelta(hours=max(1, int(hours)))
        sql = f"""
            SELECT parent_commits_sha[1] AS base_sha,
                   min(check_start_time) AS first_seen,
                   count() AS builds,
                   argMin(pull_request_number, check_start_time) AS first_pr,
                   argMin(commit_sha, check_start_time) AS first_commit,
                   argMin(version, check_start_time) AS first_version,
                   argMin(docker_tag, check_start_time) AS first_docker_tag,
                   argMin(git_ref, check_start_time) AS first_git_ref,
                   argMin(minor_version, check_start_time) AS first_minor_version
            FROM {self.db}.{table}
            WHERE repo = {{repo:String}}
              AND check_start_time >= {{since:DateTime}} AND check_start_time < {{until:DateTime}}
              AND length(parent_commits_sha) = 2
            GROUP BY base_sha
            ORDER BY first_seen
            LIMIT 64
        """
        key = [repo, since.replace(microsecond=0).isoformat(), int(hours)]
        return await self._rows(
            "builds_after",
            sql,
            {
                "repo": repo,
                "since": since.replace(microsecond=0),
                "until": until.replace(microsecond=0),
            },
            cache_key=key,
            budget_ms=self._builds_budget(),
        )
