"""The `github` kind's revalidator: its open pull requests, read again by themselves.

The issues listing moves a pull request's `updated_at` for an edit of the pull request
itself, but a review, for one, may leave it in place, so a stored open pull request can
miss text its listing never names again. The revalidation pass hands this revalidator the
open ones (`source_change_state` `open`) whose copies are due; each is read
(`github_issues.pull_detail`) through the installation the turn opened, composed as its
turn composes it, and written again only when its composed text changed
(`github_pulls.TEXT_DIGEST_KEY`), at its stored revision, which the listing's own stamp
still matches. Its commits past the detail's own page are read only for one written
(`github_issues.pull_commits`), so a check that writes nothing asks no commit page; the
facts its links come from are stored with its text or at its next listing. A pull
request GitHub answers missing for is reported gone. One of a repository whose item no
longer sets `pulls`, of one the turn left in a status other than `ok` (withdrawn from the
installation, say), or of an installation that no longer reads pull requests is skipped,
as the turn leaves it, so the pass reads nothing past what its turn reads; so is one whose
read fails otherwise: a repository GitHub no longer answers for, or a page that fails with
a server error, a body that is not JSON or no answer, which the revalidator asks once
(`page_step.ONCE`). A source none of whose items sets `pulls` runs no pass.
"""

from __future__ import annotations

import functools
from collections.abc import Sequence
from typing import Any

from server.clients import github_issues, page_step
from server.core import upstream_budget
from server.knowledge.app.revalidation import (
    RevalidateResult,
    RevalidationCopy,
    RevalidationRun,
)
from server.knowledge.app.source_sync_github import REPOSITORIES, write_pull
from server.knowledge.domain.discussion import DOCUMENT_MAX_BYTES
from server.knowledge.domain.kinds import github, github_pulls
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings


class GithubChanges:
    """Re-reads a `github` source's stored open pull requests."""

    kind = "github"

    def reads(self, src: KnowledgeSource) -> bool:
        return any(github.takes_pulls(item) for item in github.repositories_of(src).values())

    def selects(self, copy: RevalidationCopy) -> bool:
        return (
            github.is_pull(copy.source_uri) and copy.metadata.get(github.CHANGE_STATE_KEY) == "open"
        )

    async def revalidate(
        self, src: KnowledgeSource, copies: Sequence[RevalidationCopy], run: RevalidationRun
    ) -> RevalidateResult:
        result = RevalidateResult()
        # The pass follows only a turn that ended ok, which opened the installation.
        inst = run.turn.upstream
        assert isinstance(inst, github_issues.Installation)
        if not github.pulls_readable(inst.permissions):
            result.skipped = len(copies)
            return result
        items = github.repositories_of(src)
        states = run.turn.kind_state.get(REPOSITORIES) or {}
        readable = {k for k, state in states.items() if state.get("status") == "ok"}
        for copy in copies:
            if run.cut_by():
                result.stopped = "deadline"
                return result
            found = github.document_id(copy.source_uri, {})
            assert found is not None  # `selects` takes a pull request's address alone
            key = f"{found['owner']}/{found['repo']}"
            item = items.get(key)
            if item is None or not github.takes_pulls(item) or key not in readable:
                result.skipped += 1
                continue
            number = int(found["number"])
            f = {"id": copy.file_id, "modifiedTime": copy.revision}
            try:
                node = await github_issues.pull_detail(
                    inst, key, number, max_bytes=DOCUMENT_MAX_BYTES
                )
                out = await write_pull(
                    src,
                    run.turn,
                    key,
                    item,
                    f,
                    github_pulls.detail_of(node),
                    unless_digest=copy.metadata.get(github_pulls.TEXT_DIGEST_KEY, ""),
                    read_rest=functools.partial(_with_commits, inst, key, number, node),
                )
            except (github_issues.RateLimited, upstream_budget.Unavailable):
                result.stopped = "rate_limited"
                return result
            except github_issues.NotFound:
                result.gone.append(copy.file_id)
                continue
            except github_issues.CredentialRefused:
                raise  # not about this copy: the pass ends with an error
            except (github_issues.VendorError, page_step.PageStuck):
                result.skipped += 1
                continue
            if out in ("written", "unchanged"):
                result.checked += 1
                result.changed += out == "written"
            else:
                result.skipped += 1
        return result


async def _with_commits(
    inst: github_issues.Installation, key: str, number: int, node: dict[str, Any]
) -> github_pulls.PullDetail:
    """The detail `node` read of pull request `number` of repository `key`, with its
    earlier commits read as a turn reads them."""
    full = await github_issues.pull_commits(
        inst, key, number, node, commits_max=settings.knowledge_change_alias_commits_max
    )
    return github_pulls.detail_of(full)


REVALIDATOR = GithubChanges()

__all__ = ["REVALIDATOR", "GithubChanges"]
