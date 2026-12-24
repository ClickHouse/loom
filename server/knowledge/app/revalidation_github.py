"""The `github` kind's revalidator: its open pull requests, read again by themselves.

The issues listing moves a pull request's `updated_at` for an edit of the pull request
itself, but a review, for one, may leave it in place, so a stored open pull request can
miss text its listing never names again. The revalidation pass hands this revalidator the
open ones (`source_change_state` `open`) whose copies are due; each is read
(`github_issues.pull_detail`) and composed as its turn composes it, and written again only
when its composed text changed (`github_pulls.TEXT_DIGEST_KEY`), at its stored revision,
which the listing's own stamp still matches. A pull request GitHub answers missing for is
reported gone; one of a repository whose item no longer sets `pulls`, or of an installation
that no longer reads pull requests, is skipped, as the turn leaves it, and so is one whose
read fails otherwise: a repository GitHub no longer answers for, or a page that fails with
a server error or no answer, which the revalidator asks once (`page_step.ONCE`). A source
none of whose items sets `pulls` runs no pass.
"""

from __future__ import annotations

from collections.abc import Sequence

from server.clients import github_issues, page_step
from server.core import upstream_budget
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.app.revalidation import (
    RevalidateResult,
    RevalidationCopy,
    RevalidationRun,
)
from server.knowledge.app.source_sync_github import application, write_pull
from server.knowledge.domain.discussion import DOCUMENT_MAX_BYTES
from server.knowledge.domain.kinds import github, github_pulls
from server.knowledge.domain.sources import KnowledgeSource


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
        credential = await source_ops.credential_for(src, deadline=run.stop_after)
        try:
            inst = await github_issues.installation(
                application(credential if isinstance(credential, str) else "")
            )
        except (github_issues.RateLimited, upstream_budget.Unavailable):
            result.stopped = "rate_limited"
            return result
        if not github.pulls_readable(inst.permissions):
            result.skipped = len(copies)
            return result
        items = github.repositories_of(src)
        for copy in copies:
            if run.cut_by():
                result.stopped = "deadline"
                return result
            found = github.document_id(copy.source_uri, {})
            assert found is not None  # `selects` takes a pull request's address alone
            key = f"{found['owner']}/{found['repo']}"
            item = items.get(key)
            if item is None or not github.takes_pulls(item):
                result.skipped += 1
                continue
            try:
                node = await github_issues.pull_detail(
                    inst, key, int(found["number"]), max_bytes=DOCUMENT_MAX_BYTES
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
            f = {"id": copy.file_id, "modifiedTime": copy.revision}
            await sync.require_current(src)
            out = await write_pull(
                src,
                run.turn,
                key,
                item,
                f,
                github_pulls.detail_of(node),
                unless_digest=copy.metadata.get(github_pulls.TEXT_DIGEST_KEY, ""),
            )
            if out in ("written", "unchanged"):
                result.checked += 1
                result.changed += out == "written"
            else:
                result.skipped += 1
        return result


REVALIDATOR = GithubChanges()

__all__ = ["REVALIDATOR", "GithubChanges"]
