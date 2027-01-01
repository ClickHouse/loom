"""The fresh read of a cited `github` issue: the issue's own lookup through its source's
App installation, its redirect never followed, registered with `read_item` when this
module is imported.

The order is fixed. Before any request goes out, the address must name an issue of one of
the source's repositories, and the source's sync state must hold GitHub's id of that
repository and show it readable as a turn reads it: public as its last turn found it, or
private under a person's statement that covers its id (`github.readable_id`). An address
outside them, a repository no turn has listed yet and a private one no statement covers
read `no_access` with nothing sent: the source's credential reads nothing past what its
turn reads, and the id is what tells an issue moved to another repository (`moved`) from
a rename of its own repository (`unknown`), as the sync's retirement tells them. A pull
request's address in a repository readable that way reads `unknown` with nothing sent:
its sync and the revalidation of the open ones read it again. A read costs the lookup
alone, and the comment query when the text is asked for. The installation's token is
minted at most once every TOKEN_TTL_S for each org and credential in a process, concurrent
reads that find none joining one mint, and kept only in its memory; a refused credential
drops the token it refused, so the next read mints the token again and checks the
installation's permissions again.

A 404 or 410 reads `gone`, which asks the source's sync to run; only the sync's own
lookup, after it checked that the installation still reads the repository, retires a
copy. A 403 that is no rate limit reads `no_access`; any other upstream failure reads
nothing (`unavailable`). Nothing is written, and the only log line names the source and
the outcome.
"""

from __future__ import annotations

import dataclasses
import logging
import time
from collections.abc import Mapping
from typing import Any, Final

from server.clients import github_feed, github_issues, page_step
from server.clients.github_issues import Installation, IssueLookup
from server.core.datetimes import parse_iso_aware
from server.core.hashing import sha256_text
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.knowledge.app import read_item, source_sync_github
from server.knowledge.app.read_item import ItemRead, ReadOptions, ReadUnavailable
from server.knowledge.domain import kinds
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.issues import EVENT_FIELDS_KEY, compose_issue
from server.knowledge.domain.sources import KnowledgeSource, json_object
from server.knowledge.store import sources as source_store

log = logging.getLogger("loom.knowledge.read_item")

TEXT_COMMENT_BYTES: Final = 200_000  # not a setting: a fresh read's share of the comment query
TOKEN_TTL_S: Final = 1_800.0  # not a setting: well under the hour an installation token lasts
# The minted installation of each org and credential digest, so a read costs its lookup.
_INSTALLATIONS: TtlCache[str, Installation] = TtlCache(
    TOKEN_TTL_S, name="knowledge.github_installations", maxsize=1_000
)
# The mint running for each cache key, which concurrent reads join.
_MINTS: SingleFlight[str, Installation] = SingleFlight()

_NO_ACCESS = ItemRead(state="no_access")
_UNKNOWN = ItemRead(state="unknown")
_CREDENTIAL = ReadUnavailable("credential")
_UNAVAILABLE = ReadUnavailable("unavailable")


def item_read(found: IssueLookup, *, digest: str) -> ItemRead:
    """What an issue's lookup answered, as a fresh read reports it: `present` with its
    state, title and link, and its revision as its sync stamps the copy (`digest` is that
    of its repository item's ignore lists and its source's history fields), `gone` for a
    deleted issue and `moved` for one transferred to another repository. A rename of its
    repository, and a change request answered at an issue's number, read `unknown`."""
    if found.outcome == "gone":
        return ItemRead(state="gone", status="deleted")
    if found.outcome == "moved":
        return ItemRead(state="moved")
    issue = found.issue
    if found.outcome != "present" or issue is None or "pull_request" in issue:
        return _UNKNOWN
    updated_at = str(issue.get("updated_at") or "")
    state, number = issue.get("state"), issue.get("number")
    title = str(issue.get("title") or "")
    return ItemRead(
        state="present",
        revision=github.revision(updated_at, digest) if updated_at else None,
        source_modified_at=parse_iso_aware(updated_at),
        status=state if state in ("open", "closed") else None,
        title=f"#{number} {title}" if type(number) is int else title or None,
        permalink=str(issue.get("html_url") or "") or None,
    )


async def read_github_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """The issue at `address` as GitHub answers its lookup now, under the source's App
    credential (`opts.credential`)."""
    loc = github.document_id(address, {})
    key = f"{loc['owner']}/{loc['repo']}".lower() if loc is not None else ""
    item = github.repositories_of(src).get(key)
    if loc is None or item is None:
        return _NO_ACCESS
    try:
        states = await source_store.read_states(src.org, src.namespace, {src.name: src.source_id})
    except Exception as e:  # noqa: BLE001 — a sync state that cannot be read reads nothing upstream
        log.debug("github read_item %s: state unread: %s", src.source_id, type(e).__name__)
        return _UNAVAILABLE
    detail = json_object((states.get(src.name) or {}).get("detail", ""))
    repo_id = github.readable_id(detail, key, src.kind_options)
    if repo_id is None:
        return _NO_ACCESS
    if github.is_pull(address):
        return _UNKNOWN
    credential = opts.credential if isinstance(opts.credential, str) else ""
    try:
        app = source_sync_github.application(credential)
    except ValueError:
        return _CREDENTIAL  # a stored credential that no longer parses, '' included
    cache_key = f"{src.org}:{sha256_text(credential)}"
    inst: Installation | None = None
    try:
        inst = await _installation(cache_key, app)
        found = await github_issues.lookup(inst, key, int(loc["number"]), repo_id=repo_id)
    except github_issues.RateLimited as e:
        return ReadUnavailable("rate_limited", e.retry_after_s)
    except github_issues.CredentialRefused:
        # A 401, a refused mint or an installation that holds more than reads: the next
        # read mints and checks again. Only the refused token is dropped, never one that
        # another read minted since.
        if inst is not None and _INSTALLATIONS.get(cache_key) is inst:
            _INSTALLATIONS.pop(cache_key)
        return _CREDENTIAL
    except github_issues.VendorError as e:
        return _NO_ACCESS if e.status == 403 else _UNAVAILABLE
    fields = kinds.option(src, EVENT_FIELDS_KEY)
    read = item_read(found, digest=github.revision_digest(item, fields))
    if read.state == "present" and opts.text and read.revision != opts.stored_revision:
        read = await _with_text(inst, key, item, found.issue or {}, read)
    log.debug("github read_item %s: %s", src.source_id, read.state)
    return read


async def _installation(cache_key: str, app: github_feed.Application) -> Installation:
    """The installation this process holds under `cache_key`, else one minted now,
    joining a mint under way for it."""
    if (inst := _INSTALLATIONS.get(cache_key)) is not None:
        return inst
    return await _MINTS.run(cache_key, lambda: _mint(cache_key, app))


async def _mint(cache_key: str, app: github_feed.Application) -> Installation:
    """`app`'s installation, minted now and kept TOKEN_TTL_S from the mint's start."""
    started = time.monotonic()
    inst = await github_issues.installation(app)
    _INSTALLATIONS.put(cache_key, inst, started=started)
    return inst


async def _with_text(
    inst: Installation,
    key: str,
    item: Mapping[str, Any],
    issue: Mapping[str, Any],
    read: ItemRead,
) -> ItemRead:
    """`read` with the issue's text, its body and comments composed as its sync composes
    them, without the History of field changes its sync reads, which would cost a fresh
    read the timeline's queries, and with the comments read up to TEXT_COMMENT_BYTES where
    its sync reads up to the document's bound, so a long thread's text holds fewer comments
    than its copy; `read` as it is when the comments cannot be read, and for an issue the
    item's ignore lists leave out by a label or its author, which its sync does not store."""
    nodes: list[dict[str, Any]] = []
    if issue.get("comments") != 0:
        try:
            nodes, _ = await github_issues.comments(
                inst, key, int(issue["number"]), max_bytes=TEXT_COMMENT_BYTES
            )
        except (github_issues.VendorError, page_step.PageStuck):
            return read
    record = github.record_of(issue, nodes, key)
    composed = compose_issue(record, github.ignore_lists(record, item), store_kind="github")
    return read if composed is None else dataclasses.replace(read, text=composed.text)


read_item.register("github", read_github_item)
