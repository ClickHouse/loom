"""One sync turn of a `github` source: the issues of its repositories, read through a
GitHub App installation (`server.clients.github_issues`). The pass, its bounds, the waits
and the state it records are `server.knowledge.app.source_sync`'s; this module lists,
fetches and writes the issues of one source.

Each turn mints an installation token, reads the installation's repositories, then lists
each repository's issues changed since its own stamp, oldest change first, pull requests
left out. An issue whose stored copy has the listed revision is skipped without a fetch;
a changed one has its comments read (only when it has any), is composed with them as its
turns and written through `native_write`, so the namespace's speaker suppression and
keep-out apply to every write. The stamp moves after each page whose issues were all
handled, to the page's latest change less a margin and never past the listing's start
less the same margin, so a turn that stops resumes from the last whole page; once an
issue of the listing waits, the stamp stays below that issue's change, so the next
listing names it again. The repositories are read in turn order from where the last turn
stopped.

A repository whose last full listing is older than the full interval, or that a full
sync request or a released held issue names, is then listed whole, from its own cursor
(`full_since`), so an issue that did not change is named too; a full listing the pass
cuts resumes from that cursor at the next turn.

A repository the installation lists, or one GitHub answers the token for (a list that
stopped early can miss one), is read, unless it is private and no person attested that
the namespace's readers are its audience. A rate limit and a refused credential end the
turn; a repository the turn cannot read, or whose listing fails, is `no_access` with the
reason in its state, fails the turn and keeps its stamp, and the others are read.
"""

from __future__ import annotations

import functools
import logging
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from server.clients import github_feed, github_issues, upstream_draw
from server.clients.github_issues import Installation, InstalledRepo
from server.core.datetimes import parse_iso_aware, utc_now
from server.core.errors import ChecksRequiredError, ValidationError
from server.knowledge.app import native_write, sync_health
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.discussion import DOCUMENT_MAX_BYTES, ItemMeta
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.issues import compose_issue
from server.knowledge.domain.sources import KnowledgeSource, json_object

log = logging.getLogger("loom.knowledge.source_sync")

REPOSITORIES = "github_repositories"  # the sync-state key of each repository's own state
NEXT = "github_next"  # the sync-state key of the repository the next turn starts with
LISTING = "list"  # a repository's `phase` while a full listing of it is under way


def application(credential: str) -> github_feed.Application:
    """What mints the source's installation token, from its stored credential; ValueError
    with `github.CREDENTIAL_FORM` for any other text."""
    app = github.parse_credential(credential)
    return github_feed.Application(app.app_id, app.installation_id, app.private_key)


@dataclass
class _Repository:
    """What one turn did in one repository, for its state and its log line."""

    key: str
    item: Mapping[str, Any]
    state: dict[str, Any]
    digest: str = ""
    written: dict[str, str] = field(default_factory=dict)  # file id -> the revision written
    # The change time of the listing's first issue that waits: its cursor stays below it.
    held_at: str = ""
    counts: Counter[str] = field(default_factory=Counter)


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """List each repository's changed issues and write them; the repositories' states go
    into the sync state whatever the turn's ending."""
    detail = json_object(state.get("detail", ""))
    result = sync.TurnResult()
    sync.start_waits(result, detail)
    stored_states = detail.get(REPOSITORIES)
    states: dict[str, Any] = dict(stored_states) if isinstance(stored_states, dict) else {}
    try:
        app = application(source_ops.credential_of(src, warn=False))
    except ValueError:
        # Fail closed: a credential that no longer opens is never read as "no auth".
        result.fail("credential_invalid", "the stored credential no longer opens; rotate it")
        return result
    try:
        inst = await github_issues.installation(app)
        # A list that stopped early is no evidence: `_access` asks GitHub of one it misses.
        installed, _complete = await github_issues.installed_repositories(inst)
    except github_issues.PermissionRefused as e:
        result.fail("credential_invalid", "write permission: " + ", ".join(e.names))
        return result
    except github_issues.RateLimited:
        _limited(result)
        return result
    except github_issues.VendorError as e:
        status = (
            "credential_invalid" if isinstance(e, github_issues.CredentialRefused) else "failed"
        )
        result.fail(status, sync.client_error(e))
        return result
    by_name = {r.full_name: r for r in installed}
    stored = await sync.stored_copies_with_room(src, result)
    copies = Counter(_repository_of(k) for k in stored)
    # A held issue a required suite released is named by a full listing alone.
    released = {_repository_of(k) for k in result.checks_released}
    items = [i for i in src.items if i.get("type") == "repository" and i.get("id")]
    keys = [str(i["id"]) for i in items]
    start = keys.index(detail[NEXT]) if detail.get(NEXT) in keys else 0
    kept: dict[str, Any] = {}
    next_key = keys[start] if keys else ""
    for n, item in enumerate(items[start:] + items[:start]):
        key = str(item["id"])
        repo = _Repository(key, item, dict(states.get(key) or {}))
        kept[key] = repo.state
        next_key = key
        if bound := run.cut_by():
            result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
            break
        full = _full_due(repo.state, detail, released=key in released)
        unchanged = result.unchanged
        go_on = await _repository(src, inst, by_name, repo, stored, run, result, full=full)
        if result.unchanged > unchanged:
            repo.counts["unchanged"] = result.unchanged - unchanged
        _counted(repo, copies, stored)
        _logged(src, repo)
        if not go_on:
            break
        next_key = keys[(start + n + 1) % len(keys)]
    # A repository the turn did not reach keeps its state; one no longer an item drops it.
    kept.update({k: states[k] for k in keys if k not in kept and isinstance(states.get(k), dict)})
    result.kind_state[REPOSITORIES] = kept
    result.kind_state[NEXT] = next_key
    return result


def _full_due(state: Mapping[str, Any], detail: Mapping[str, Any], *, released: bool) -> bool:
    """Whether the repository is listed whole this turn, after its changes: a full listing
    of it is under way, a held issue of it was `released`, a full sync was asked for since
    its last full listing, or that one is older than the full interval (`sync.full_due`)."""
    if state.get("phase") == LISTING or released:
        return True
    last = str(state.get("full_listed_at") or "")
    if detail.get("full"):
        asked, done = parse_iso_aware(detail.get("requested_at")), parse_iso_aware(last)
        if asked is None or done is None or done < asked:
            return True
    return sync.full_due({"full_listed_at": last})


async def _repository(
    src: KnowledgeSource,
    inst: Installation,
    installed: Mapping[str, InstalledRepo],
    repo: _Repository,
    stored: Mapping[str, dict[str, str]],
    run: sync.Pass,
    result: sync.TurnResult,
    *,
    full: bool,
) -> bool:
    """List and write one repository's changed issues, then with `full` every one of them;
    False when the turn must stop."""
    readable = await _access(src, inst, installed, repo, result)
    if not readable:
        return readable is not None
    repo.digest = github.ignore_digest(repo.item)
    started = utc_now()
    from_start = not sync.valid_stamp(str(repo.state.get("stamp") or ""))
    ended = await _listing(src, inst, repo, stored, run, result, "stamp", started)
    if not ended:
        return ended is not None
    repo.state.update(status="ok", status_reason="", reset_at="", listed_at=started.isoformat())
    if from_start:
        _listed_whole(repo.state, started)  # a listing from the start named every issue
        return True
    if not full:
        return True
    repo.state["phase"] = LISTING
    started = utc_now()
    ended = await _listing(src, inst, repo, stored, run, result, "full_since", started)
    if ended:
        _listed_whole(repo.state, started)
    return ended is not None


async def _listing(
    src: KnowledgeSource,
    inst: Installation,
    repo: _Repository,
    stored: Mapping[str, dict[str, str]],
    run: sync.Pass,
    result: sync.TurnResult,
    cursor: str,
    started: datetime,
) -> bool | None:
    """List the repository's issues from the stamp its state holds under `cursor` ('' or
    none: from the first), every page: True once the last page was handled with no issue
    waiting, False when the listing failed or an issue waits, None when the turn must stop.
    After each page whose issues were all handled the cursor moves (`_stamp`), held below
    the change of the listing's first issue that waits."""
    stamp = str(repo.state.get(cursor) or "")
    since, url = (stamp if sync.valid_stamp(stamp) else ""), ""
    repo.held_at = ""
    while True:
        try:
            page = await github_issues.issue_page(inst, repo.key, since=since, url=url)
        except github_issues.RateLimited:
            _limited(result, repo.state)
            return None
        except github_issues.CredentialRefused as e:
            result.fail("credential_invalid", sync.client_error(e))
            return None
        except github_issues.VendorError as e:
            # This repository's listing failed: its cursor stays, the others are read.
            return _no_access(result, repo, f"http_{e.status}")
        for entry in page.issues:
            if not await _issue(src, inst, repo, entry, stored, run, result):
                return None
        if newest := repo.held_at or page.newest:
            repo.state[cursor] = _stamp(newest, started, since)
        if not page.next_url:
            return not repo.held_at
        url = page.next_url


def _listed_whole(state: dict[str, Any], started: datetime) -> None:
    """A listing that started at `started` named every issue of the repository."""
    state.update(phase="", full_since="", full_listed_at=started.isoformat())


async def _access(
    src: KnowledgeSource,
    inst: Installation,
    installed: Mapping[str, InstalledRepo],
    repo: _Repository,
    result: sync.TurnResult,
) -> bool | None:
    """Whether the turn reads the repository: True, False (it is skipped this turn, `no_access`
    with the reason, and the turn fails) or None (a rate limit or a refused credential ended
    the turn). One the installation lists is read, and so is one GitHub answers the token
    for, which a list that stopped early may have missed; a private one only once a person
    attested the source's private repositories."""
    found = installed.get(repo.key)
    if found is None:
        try:
            found = await github_issues.repository(inst, repo.key)
        except github_issues.RateLimited:
            _limited(result, repo.state)
            return None
        except github_issues.CredentialRefused as e:
            result.fail("credential_invalid", sync.client_error(e))
            return None
        except github_issues.VendorError as e:
            return _no_access(result, repo, f"http_{e.status}")
    repo.state["repo_id"] = found.repo_id
    if found.private and not github.attested(src.kind_options):
        return _no_access(result, repo, "private_unattested")
    return True


def _no_access(result: sync.TurnResult, repo: _Repository, reason: str) -> bool:
    """The repository is not read on this turn: its state says why, and the turn fails
    naming it. False, as `_access` answers a skipped repository."""
    repo.state.update(status="no_access", status_reason=reason, reset_at="")
    result.fail("failed", f"no_access: {repo.key}")
    return False


async def _issue(
    src: KnowledgeSource,
    inst: Installation,
    repo: _Repository,
    entry: dict[str, Any],
    stored: Mapping[str, dict[str, str]],
    run: sync.Pass,
    result: sync.TurnResult,
) -> bool:
    """Handle one listed issue through `sync.sync_item`; False when the turn must stop."""
    n, title = int(entry["number"]), str(entry.get("title") or "")
    f = {
        "id": github.file_id(repo.key, n),
        "name": f"#{n} {title}",
        "modifiedTime": github.revision(str(entry["updated_at"]), repo.digest),
        "webViewLink": str(entry.get("html_url") or ""),
        "uri": github.address(repo.key, n),
    }
    if repo.written.get(f["id"]) == f["modifiedTime"]:
        return True  # a full listing names what the turn's listing of changes wrote
    result.documents_seen += 1
    if why := github.ignored(entry, repo.item):
        repo.counts[f"ignored_{why}"] += 1
        return True
    meta = ItemMeta(
        item_id=f["id"],
        address=f["uri"],
        item_type=github.ITEM_TYPE,
        item_time=parse_iso_aware(entry["updated_at"]),
        title=f["name"],
    )
    write = functools.partial(_fetch_and_write, src, inst, repo, entry, f, result)
    return await sync.sync_item(
        src,
        f,
        f["uri"],
        stored.get(f["id"]),
        run,
        result,
        write,
        address_prefix=github.ADDRESS_ROOT,
        meta=meta,
    )


async def _fetch_and_write(
    src: KnowledgeSource,
    inst: Installation,
    repo: _Repository,
    entry: dict[str, Any],
    f: dict[str, Any],
    result: sync.TurnResult,
) -> str:
    """Read one issue's comments, compose it and write it: `written`, `skipped`,
    `waiting`, `given_up`, `held` or `stop`, as `sync.sync_item` expects."""
    out = await _write(src, inst, repo, entry, f, result)
    repo.counts[out] += 1
    if out == "waiting":
        # Listed by change, oldest first: the first issue that waits is the earliest.
        repo.held_at = repo.held_at or str(entry["updated_at"])
    elif out == "written":
        repo.written[f["id"]] = f["modifiedTime"]
    return out


async def _write(
    src: KnowledgeSource,
    inst: Installation,
    repo: _Repository,
    entry: dict[str, Any],
    f: dict[str, Any],
    result: sync.TurnResult,
) -> str:
    n = int(entry["number"])
    nodes: list[dict[str, Any]] = []
    total = 0
    listed = entry.get("comments")
    # An issue with no comment costs no comment query.
    if type(listed) is not int or listed > 0:
        try:
            nodes, total = await github_issues.comments(
                inst, repo.key, n, max_bytes=DOCUMENT_MAX_BYTES
            )
        except github_issues.RateLimited:
            _limited(result, repo.state)
            return "stop"
        except github_issues.CredentialRefused as e:
            result.fail("credential_invalid", sync.client_error(e))
            return "stop"
        except github_issues.NotFound:
            return sync.give_up(f, result, "not_found")
        except github_issues.TooLarge:
            return sync.give_up(f, result, "too_large")
        except github_issues.VendorError as e:
            return sync.wait(f, result, "comments_unread", sync.client_error(e))
    record = github.record_of(entry, nodes, repo.key)
    composed = compose_issue(record, github.ignore_lists(record, repo.item), store_kind="github")
    if composed is None:
        repo.counts["ignored_compose"] += 1
        return "skipped"
    unread = max(0, total - len(nodes))
    for reason, count in composed.dropped.items():
        repo.counts[f"dropped_{reason}"] += count
    if composed.cut_comments or unread:
        result.comments_cut += 1
    doc = github.document(entry, composed, repo.key, digest=repo.digest, unread_comments=unread)
    await sync.require_current(src)
    try:
        out = await native_write.write_native(src, doc)
    except ChecksRequiredError as e:
        return sync.hold_for_checks(f, result, e)
    except ValidationError as e:
        # The write refuses this issue whatever the pass: it will not go through.
        code = e.to_detail().get("code") or "invalid"
        return sync.give_up(f, result, f"write_refused:{code}")
    except Exception as e:  # noqa: BLE001 — one issue's write must not stop the others
        log.warning("knowledge_source_sync: writing %s failed: %s", f["id"], e)
        return sync.wait(f, result, f"write_failed:{type(e).__name__}", type(e).__name__)
    return sync.counted(result, out == "written")


def _stamp(newest: str, started: datetime, since: str) -> str:
    """Where the repository's next listing starts after a whole page: the page's latest
    change less the margin, never past the listing's start less the margin and never
    before where this listing started."""
    seen = parse_iso_aware(newest) or started
    at = sync.stamp_of(min(seen, started) - timedelta(seconds=sync.STAMP_SKEW_S))
    return max(at, since)


def _limited(result: sync.TurnResult, state: dict[str, Any] | None = None) -> None:
    """The turn ends rate limited; the repository being read shows when the budget lets
    its next request out."""
    result.fail("rate_limited", "rate_limited")
    if state is not None:
        scope = upstream_draw.current()
        state["status"] = "rate_limited"
        state["reset_at"] = sync_health.paused_text(scope.paused_until if scope else None)


def _repository_of(file_id: str) -> str:
    """The `<owner>/<name>` of an issue's file id (`<owner>/<name>#<number>`)."""
    return file_id.rpartition("#")[0]


def _counted(repo: _Repository, copies: Mapping[str, int], stored: Collection[str]) -> None:
    """The repository's stored copies after the turn: those it held (`copies`, the turn's
    count of the `stored` copies by repository) and those it wrote new."""
    repo.state["documents"] = copies.get(repo.key, 0) + sum(k not in stored for k in repo.written)


def _logged(src: KnowledgeSource, repo: _Repository) -> None:
    """One line a repository a turn: counts and its status, never a title or a body."""
    log.info(
        "knowledge_source_sync: github source %s repository %s: %s status=%s",
        src.source_id,
        repo.key,
        " ".join(f"{k}={v}" for k, v in sorted(repo.counts.items())) or "nothing",
        repo.state.get("status") or "-",
    )


__all__ = ["NEXT", "REPOSITORIES", "application", "turn"]
