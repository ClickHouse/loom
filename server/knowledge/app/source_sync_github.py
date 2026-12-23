"""One sync turn of a `github` source: the issues of its repositories, read through a
GitHub App installation (`server.clients.github_issues`). The pass, its bounds, the waits
and the state it records are `server.knowledge.app.source_sync`'s; this module lists,
fetches and writes the issues of one source.

Each turn mints an installation token, reads the installation's list of repositories as
far as it names the source's, then lists each repository's issues changed since its own
stamp, oldest change first, pull requests left out. Each page after the first is asked
from the change time the page before reached, so an issue changed between two requests,
which moves to the end of the order, shifts no other past the listing; the turn's
document bound and the pass's time bound are checked before each page. An issue whose
stored copy has the listed revision is skipped without a fetch; a changed one has its
comments read (only when it has any), is composed with them as its turns and written
through `native_write`, so the namespace's speaker suppression and keep-out apply to
every write. The stamp moves after each page whose issues were all handled, to the
page's latest change less a margin and never past the listing's start less the same
margin, so a turn that stops resumes from the last whole page; once an issue of the
listing waits, the stamp stays below that issue's change, so the next listing names it
again. A wait or a held write recorded at a change the listing passed without naming its
issue is dropped: the issue is gone, or listed again at its new change. The repositories
are read in turn order, the next turn starting after the last one this turn began.

A repository whose last full listing is older than the full interval, whose ignore lists
changed, or that a full sync request or a released held issue names, is then listed
whole, from its own cursor (`full_since`), so an issue that did not change is named too.
A full listing stays due until it reaches its end, so one the turn's listing of changes or
the pass cut short runs at a later turn, from that cursor, and counts from its own start
(`full_started_at`); a full sync asked for after that start lists the repository again
from its first issue. Each full listing that starts after another completed gives the
repository's given-up issues one more try. A listing from no stamp, which may take several
turns, counts as a full one once it ends, unless a full sync was asked for after it began.

A repository the installation lists, or one GitHub answers the token for (a list that
stopped early can miss one), is read, unless it is private and no person attested that
the namespace's readers are its audience. A rate limit and a refused credential end the
turn; a repository the turn cannot read, or whose listing fails, is `no_access` with the
reason in its state, fails the turn and keeps its stamp, and the others are read; one the
turn reads is `ok` again. A page past the client's byte bound is asked again in smaller
pages first, and the page after it in a full one.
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
# How far before the latest change of a page the next page is asked from: GitHub's times
# are to the second, and the issues of that second the page held are passed over.
_PAGE_OVERLAP = timedelta(seconds=1)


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
    # Each issue the turn's listings handled, by file id, at the revision listed: a full
    # listing passes over those the listing of changes handled.
    handled: dict[str, str] = field(default_factory=dict)
    written: set[str] = field(default_factory=set)  # the file ids the turn wrote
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
    # A repository no longer an item keeps its entry: its copies stay under its name.
    kept: dict[str, Any] = (
        {k: v for k, v in stored_states.items() if isinstance(v, dict)}
        if isinstance(stored_states, dict)
        else {}
    )
    items = [i for i in src.items if i.get("type") == "repository" and i.get("id")]
    keys = [str(i["id"]) for i in items]
    opened = await _installation(src, run, result, keys)
    if opened is None:
        return result
    inst, by_name = opened
    stored = await sync.stored_copies_with_room(src, result)
    copies = Counter(_repository_of(k) for k in stored)
    # A held issue a required suite released is named by a full listing alone.
    released = {_repository_of(k) for k in result.checks_released}
    # No listing names an issue of a repository no longer an item: its waits and held
    # writes say nothing any more.
    named = set(keys)
    recorded = (*result.waits, *result.checks_held)
    sync.forget_files(result, [k for k in recorded if _repository_of(k) not in named])
    start = keys.index(detail[NEXT]) if detail.get(NEXT) in keys else 0
    next_key = keys[start] if keys else ""
    ended = False  # a repository's full listing ended on this turn
    for n, item in enumerate(items[start:] + items[:start]):
        key = str(item["id"])
        repo = _Repository(key, item, dict(kept.get(key) or {}), github.ignore_digest(item))
        kept[key] = repo.state
        next_key = key
        if bound := run.cut_by():
            result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
            break
        _follow_lists(repo)
        unchanged, listed = result.unchanged, repo.state.get("full_listed_at")
        go_on = await _repository(
            src, inst, by_name, repo, stored, run, result, detail=detail, released=key in released
        )
        ended = ended or repo.state.get("full_listed_at") != listed
        if result.unchanged > unchanged:
            repo.counts["unchanged"] = result.unchanged - unchanged
        _counted(repo, copies, stored)
        _logged(src, repo)
        # Each repository keeps its own cursor: one the turn stopped in resumes from it
        # when the rotation reaches it again, and the ones after it are not held back.
        next_key = keys[(start + n + 1) % len(keys)]
        if not go_on:
            break
    result.kind_state[REPOSITORIES] = kept
    result.kind_state[NEXT] = next_key
    # The copies then hold every repository's issues as a full listing named them.
    result.listed_whole = ended and all((kept.get(k) or {}).get("full_listed_at") for k in keys)
    return result


async def _installation(
    src: KnowledgeSource, run: sync.Pass, result: sync.TurnResult, keys: Collection[str]
) -> tuple[Installation, dict[str, InstalledRepo]] | None:
    """The installation's token and the repositories its list names, by name, read as far
    as it names the source's `keys`; None when the credential or a rate limit ends the
    turn, with the reason in `result`."""
    try:
        credential = await source_ops.credential_for(src, deadline=run.budget.stop_after)
    except (ValidationError, TimeoutError):
        result.fail("credential_invalid", "the source connection is unavailable")
        return None
    try:
        app = application(credential if isinstance(credential, str) else "")
    except ValueError:
        # Fail closed: a credential that no longer opens is never read as "no auth".
        result.fail("credential_invalid", "the stored credential no longer opens; rotate it")
        return None
    try:
        inst = await github_issues.installation(app)
        # A list that stopped early is no evidence: `_access` asks GitHub of one it misses.
        installed, _complete = await github_issues.installed_repositories(inst, keys)
    except github_issues.PermissionRefused as e:
        # Cut like every turn failure built from a client error (`client_error`).
        named = ("write permission: " + ", ".join(e.names))[:200]
        result.fail("credential_invalid", named)
        return None
    except github_issues.RateLimited:
        _limited(result)
        return None
    except github_issues.VendorError as e:
        status = (
            "credential_invalid" if isinstance(e, github_issues.CredentialRefused) else "failed"
        )
        result.fail(status, sync.client_error(e))
        return None
    return inst, {r.full_name: r for r in installed}


def _follow_lists(repo: _Repository) -> None:
    """Record the item's ignore lists by their digest. Once the repository has a stamp, a
    change of them changed every issue's revision: a full listing of it starts afresh, so
    each issue is written again under the lists as they are now. A listing from no stamp
    names every issue anyway."""
    state = repo.state
    if str(state.get("ignore_digest") or "") == repo.digest:
        return
    state["ignore_digest"] = repo.digest
    if sync.valid_stamp(str(state.get("stamp") or "")):
        _list_again(state)
        # A first listing still under way named its earlier issues under the old lists.
        state.pop("first_listing_at", None)


def _follow_request(state: dict[str, Any], detail: Mapping[str, Any]) -> None:
    """Start the repository's full listing under way again from its first issue when a full
    sync was asked for after it began: the pages it listed were read before the request."""
    if state.get("phase") != LISTING or not detail.get("full"):
        return
    asked = parse_iso_aware(detail.get("requested_at"))
    begun = parse_iso_aware(state.get("full_started_at"))
    if asked is not None and begun is not None and begun < asked:
        _list_again(state)


def _list_again(state: dict[str, Any]) -> None:
    """A full listing of the repository is due, from its first issue."""
    state.update(phase=LISTING, full_since="")
    state.pop("full_started_at", None)


def _asked_after(detail: Mapping[str, Any], at: Any) -> bool:
    """Whether a full sync waits that was asked for after `at`, or at a time not known."""
    if not detail.get("full"):
        return False
    asked, done = parse_iso_aware(detail.get("requested_at")), parse_iso_aware(at)
    return asked is None or done is None or done < asked


def _full_due(state: Mapping[str, Any], detail: Mapping[str, Any], *, released: bool) -> bool:
    """Whether the repository is listed whole this turn, after its changes: a full listing
    of it is due or under way (its ignore lists changed, or one did not reach its end), a
    held issue of it was `released`, a full sync was asked for after its last full listing
    began, or that one is older than the full interval (`sync.full_due`)."""
    if state.get("phase") == LISTING or released:
        return True
    last = str(state.get("full_listed_at") or "")
    return _asked_after(detail, last) or sync.full_due({"full_listed_at": last})


async def _repository(
    src: KnowledgeSource,
    inst: Installation,
    installed: Mapping[str, InstalledRepo],
    repo: _Repository,
    stored: Mapping[str, dict[str, str]],
    run: sync.Pass,
    result: sync.TurnResult,
    *,
    detail: Mapping[str, Any],
    released: bool,
) -> bool:
    """List and write one repository's changed issues, then every one of them when a full
    listing is due (`_full_due`: `detail` is the source's sync state, `released` whether a
    held issue of the repository was); False when the turn must stop."""
    readable = await _access(src, inst, installed, repo, result)
    if not readable:
        return readable is not None
    state = repo.state
    _follow_request(state, detail)
    if full := _full_due(state, detail, released=released):
        # Before the listing of changes, which may name a given-up issue first.
        _retry_given_up(repo, result)
        # Due until it reaches its end: a listing of changes that waits or stops before it
        # leaves it for a later turn, though this one may settle the request that asked.
        state["phase"] = LISTING
    started = utc_now()
    if not sync.valid_stamp(str(state.get("stamp") or "")):
        # A listing from no stamp names every issue that was there at its start once it
        # reaches its end, however many turns it takes.
        state["first_listing_at"] = started.isoformat()
    ended = await _listing(src, inst, repo, stored, run, result, "stamp", started)
    if not ended:
        return ended is not None
    state["listed_at"] = started.isoformat()
    if first := state.pop("first_listing_at", ""):
        _listed_whole(state, first)
        # It was the full listing, unless a full sync was asked for after it began.
        if not _asked_after(detail, first):
            return True
    elif not full:
        return True
    # Its start, kept over the turns it takes: what it names is as of then.
    begun = str(state.get("full_started_at") or "") or utc_now().isoformat()
    state.update(phase=LISTING, full_started_at=begun)
    ended = await _listing(src, inst, repo, stored, run, result, "full_since", utc_now())
    if ended:
        _listed_whole(state, begun)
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
    floor = stamp if sync.valid_stamp(stamp) else ""
    since, url, size = floor, "", github_issues.PAGE_SIZES[0]
    reached: datetime | None = None  # the latest change a page of this listing reached
    repo.held_at = ""
    unnamed = _recorded_since(repo.key, result, floor)
    while True:
        if bound := run.cut_by():
            # Checked before each page: a page of unchanged issues fetches nothing, so no
            # `sync.sync_item` meets the bound. The cursor holds the last whole page.
            result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
            return None
        try:
            page = await github_issues.issue_page(
                inst, repo.key, since=since, url=url, per_page=size
            )
        except github_issues.TooLarge:
            if not (size := github_issues.smaller_page(size)):
                return _no_access(result, repo, "too_large")
            url = ""  # the same page again, from where it started, smaller
            continue
        except github_issues.RateLimited:
            _limited(result, repo.state)
            return None
        except github_issues.CredentialRefused as e:
            result.fail("credential_invalid", sync.client_error(e))
            return None
        except github_issues.VendorError as e:
            # This repository's listing failed: its cursor stays, the others are read.
            return _no_access(result, repo, _reason(e))
        for entry in page.issues:
            if not await _issue(src, inst, repo, entry, stored, run, result):
                return None
        _forget_passed(repo, result, unnamed, page.newest if page.next_url else "")
        if newest := repo.held_at or page.newest:
            repo.state[cursor] = _stamp(newest, started, floor)
        if not page.next_url:
            return not repo.held_at
        # The next page is asked from the second before this one's latest change: a next
        # link pages by offset, and an issue changed since this page was asked moves to
        # the end of the order, so the link would pass over the issue after this page.
        # The link is followed only when this page reached no later change than the one
        # before it, a run of changes in one second longer than a page. A smaller page
        # was asked for the request that passed the byte bound alone: the next one asks
        # a full page again.
        newest_at = parse_iso_aware(page.newest)
        if newest_at is not None and (reached is None or newest_at > reached):
            since, url, reached = sync.stamp_of(newest_at - _PAGE_OVERLAP), "", newest_at
            size = github_issues.PAGE_SIZES[0]
        else:
            url = page.next_url


def _listed_whole(state: dict[str, Any], started: str) -> None:
    """A listing that started at `started` named every issue of the repository."""
    state.update(phase="", full_since="", full_listed_at=started)
    state.pop("full_started_at", None)


def _retry_given_up(repo: _Repository, result: sync.TurnResult) -> None:
    """In a turn that lists the repository whole: each of its issues given up on its
    revision gets one more try, once per completed full listing of it, as
    `sync.start_waits` grants a source's, so a full listing that keeps being cut does not
    fetch them every turn."""
    listed = str(repo.state.get("full_listed_at") or "")
    if repo.state.get("retry_granted_for") == listed:
        return
    repo.state["retry_granted_for"] = listed
    sync.grant_retries(result, lambda file_id, _reason: _repository_of(file_id) == repo.key)


def _recorded_since(key: str, result: sync.TurnResult, since: str) -> dict[str, datetime]:
    """The repository's waiting issues and held writes recorded at a change at or after
    `since` ('' for any), by file id: those a listing from `since` names again."""
    low = parse_iso_aware(since) if since else None
    revisions = {k: w[0] for k, w in result.waits.items() if isinstance(w, list) and w}
    revisions.update((k, r.get("revision")) for k, r in result.checks_held.items())
    found: dict[str, datetime] = {}
    for file_id, revision in revisions.items():
        at = parse_iso_aware(str(revision or "").partition("#")[0])
        if _repository_of(file_id) == key and at is not None and (low is None or at >= low):
            found[file_id] = at
    return found


def _forget_passed(
    repo: _Repository, result: sync.TurnResult, unnamed: dict[str, datetime], upto: str
) -> None:
    """After a page whose issues were all handled: each of `unnamed` recorded at a change
    before the page's latest (`upto`; '' on the last page: every one) was passed over.
    Unless the turn handled its issue, that issue was deleted, transferred or can no longer
    be read, or changed and is listed later at its new change: its wait and held write are
    dropped, so no listing is asked for it again."""
    end = parse_iso_aware(upto) if upto else None
    passed = [k for k, at in unnamed.items() if end is None or at < end]
    for file_id in passed:
        del unnamed[file_id]
    sync.forget_files(result, [k for k in passed if k not in repo.handled])


async def _access(
    src: KnowledgeSource,
    inst: Installation,
    installed: Mapping[str, InstalledRepo],
    repo: _Repository,
    result: sync.TurnResult,
) -> bool | None:
    """Whether the turn reads the repository: True (it is `ok` unless its listing fails),
    False (it is skipped this turn, `no_access` with the reason, and the turn fails) or None
    (a rate limit or a refused credential ended the turn). One the installation lists is
    read, and so is one GitHub answers the token for, which a list that stopped early may
    have missed; a private one only once a person attested it."""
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
            return _no_access(result, repo, _reason(e))
    repo.state["repo_id"] = found.repo_id
    # A stored attestation covers the private repositories it was given for, by GitHub's
    # id: never one that turned private, or was made again, since.
    if found.private and found.repo_id not in github.attested_ids(src.kind_options):
        return _no_access(result, repo, "private_unattested")
    # Read this turn: what an earlier turn's failure or rate limit said no longer holds.
    repo.state.update(status="ok", status_reason="", reset_at="")
    return True


def _reason(e: github_issues.VendorError) -> str:
    """Why a request for a repository failed, as its state names it: `http_<status>` for
    an answered status, else what kept an answer from being read."""
    if isinstance(e, github_issues.Unreachable):
        return "unreachable"
    if isinstance(e, github_issues.TooLarge):
        return "too_large"
    return f"http_{e.status}" if e.status else "bad_answer"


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
    if repo.handled.get(f["id"]) == f["modifiedTime"]:
        return True  # a full listing names what the turn's listing of changes handled
    repo.handled[f["id"]] = f["modifiedTime"]
    result.documents_seen += 1
    if why := github.ignored(entry, repo.item):
        repo.counts[f"ignored_{why}"] += 1
        sync.forget_files(result, [f["id"]])  # never written while it is ignored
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
        repo.written.add(f["id"])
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
        # Only an ignored author or label drops an issue, and `_issue` passed those over.
        return sync.counted(result, False)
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
