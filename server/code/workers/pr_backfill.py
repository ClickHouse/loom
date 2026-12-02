"""The merged-PR history window behind the incremental sync.

The `code_pr_history` worker's sync reads only what changed since its cursor, so the
`code_pr_backfill_months` before a repository's first pass come from a walk backward
through merged PRs, resumable from a cursor in `code_index_state`. `loom code
backfill-prs` runs the walk to its end in one go; the worker runs a bounded step of it
each pass until it reaches the window's oldest day.

GitHub walks calendar days through the search API (`pr_backfill_date` = the next day to
read; merged_at is immutable, so the walk is gapless). Forgejo has no merged-date search
and walks closed PRs newest close first (`pr_backfill_page`, `pr_backfill_closed`).
A failed read stops the step with the cursor where it was.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from server.clients.github import GitHubError
from server.core.datetimes import naive_utc_now
from server.workers import pass_context


@dataclass
class BackfillStep:
    prs: int = 0
    # The walk reached the window's oldest day (Forgejo: its last page).
    done: bool = False
    # Where the next step starts: the day (GitHub) or the page (Forgejo).
    at: str = ""
    # The read that stopped the step, its cursor kept.
    error: GitHubError | None = None


def _never() -> bool:
    return False


def _quiet(_line: str) -> None:
    return None


async def github_step(
    cfg: Any,
    repo: Any,
    *,
    months: int,
    max_prs: int,
    stop: Callable[[], bool] = _never,
    progress: Callable[[str], None] = _quiet,
) -> BackfillStep:
    """Day windows backward from the cursor (today on the first step) to the window's
    oldest day. A day is written whole, so `max_prs` is checked between days."""
    from server.clients.github import merged_prs_window
    from server.code.workers.pr_history import pr_rows

    org, ns = cfg.org, cfg.namespace
    oldest = naive_utc_now().date() - timedelta(days=30 * months)
    cursor = await repo.get_state(org, ns, "pr_backfill_date")
    day = date.fromisoformat(cursor) if cursor else naive_utc_now().date()
    out = BackfillStep()
    while day >= oldest and out.prs < max_prs and not stop():
        try:
            prs = await merged_prs_window(
                cfg.repo, cfg.github_token, day.isoformat(), base=cfg.git_branch
            )
        except GitHubError as e:
            out.error = e
            break
        if prs:
            rows = await pr_rows(repo, org, ns, prs)
            pass_context.check_stop()  # after the reads: a lost lease writes nothing
            await repo.insert_rows("code_pr_history", rows)
            out.prs += len(rows)
        progress(f"  {day}: {len(prs)} merged PRs (total {out.prs})")
        day -= timedelta(days=1)
        await repo.set_state(org, ns, "pr_backfill_date", day.isoformat())
    out.at, out.done = day.isoformat(), day < oldest
    return out


async def forgejo_done(cfg: Any, repo: Any) -> bool:
    """A finished Forgejo walk leaves page 1 and no close time; a walk not yet started
    leaves no page. `forgejo_step` from there starts the walk over."""
    org, ns = cfg.org, cfg.namespace
    page = await repo.get_state(org, ns, "pr_backfill_page")
    return page == "1" and not await repo.get_state(org, ns, "pr_backfill_closed")


async def forgejo_step(
    cfg: Any,
    repo: Any,
    *,
    months: int,
    max_prs: int,
    stop: Callable[[], bool] = _never,
    progress: Callable[[str], None] = _quiet,
) -> BackfillStep:
    """Closed PRs newest close first, back to the window's oldest day, resuming after
    the close time the last step stopped at. `max_prs` should exceed the number of PRs
    closed in one second, or a resume re-reads that second and makes no progress."""
    from server.clients import forgejo
    from server.code.domain.index.remote import forgejo_api_repo
    from server.code.workers.pr_history import pr_rows

    api = forgejo_api_repo(cfg.git_remote)
    org, ns = cfg.org, cfg.namespace
    oldest = naive_utc_now() - timedelta(days=30 * months)
    page = int(await repo.get_state(org, ns, "pr_backfill_page") or 1)
    closed = await repo.get_state(org, ns, "pr_backfill_closed")
    before = datetime.fromisoformat(closed) if closed else None
    out = BackfillStep()
    while out.prs < max_prs and not stop():
        try:
            prs, nxt, before = await forgejo.merged_prs_back_to(
                api,
                cfg.github_token,
                oldest,
                max_prs=min(200, max_prs - out.prs),
                base=cfg.git_branch,
                start_page=page,
                before=before,
                max_pages=5,
            )
        except GitHubError as e:
            out.error = e
            break
        if prs:
            rows = await pr_rows(repo, org, ns, prs)
            pass_context.check_stop()
            await repo.insert_rows("code_pr_history", rows)
            out.prs += len(rows)
        progress(f"  from page {page}: {len(prs)} merged PRs (total {out.prs})")
        await repo.set_state(
            org, ns, "pr_backfill_closed", before.isoformat() if nxt and before else ""
        )
        await repo.set_state(org, ns, "pr_backfill_page", str(nxt or 1))
        if not nxt:
            out.done = True
            break
        page = nxt
    out.at = str(page)
    return out
