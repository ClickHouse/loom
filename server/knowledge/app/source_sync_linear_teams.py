"""One sync turn of a `linear` source of team or workspace items: its teams' issues with
their comments, and the projects, project updates, project documents and customer
requests its items name (`include`), read over the tracker's GraphQL API
(`server.clients.linear`). The pass, its bounds, the waits and the state it records are
`server.knowledge.app.source_sync`'s; a source of project items has its own turn
(`source_sync_linear`).

Each turn reads the source's teams. A team whose visibility is not public is withheld:
its issues are never read, and the copies it held while it was public are handed to the
privacy removal, `TEAM_REMOVALS_PER_TURN` a turn, a held one deferred. A team the
listing lacks is not visible this turn and keeps its copies.

Issues are read by streams, newest change first. A team whose issues were never read
whole has its own stream from the start; once that stream ends with nothing waiting the
team joins the source's shared stream, which reads every such team's changes since its
stamp. Before its issues a stream reads the comments changed since its comment stamp:
a comment's change need not move its issue's own time, so an issue a comment names is
read again (by id when the issue stream did not list it), its revision the later of
the two. A stream that stops keeps the cursor of the page it was reading, and its stamp
moves only once its last page was handled with nothing waiting, to the newest change
its first page showed, never past that read's start less the skew margin.

An issue whose stored copy has the listed revision is skipped without a fetch; a
changed one has every comment read and is written through `native_write`, so the
namespace's speaker suppression and keep-out apply to every write. Each other data set
has a stream of its own over the visible teams whose items name it; customer requests
are read only while the namespace is restricted, and their copies are removed for
privacy once it is not.

A full turn (`source_sync.full_due`, or a full sync request) lists every id of each
team whose issues were read whole and of each data set, oldest listing first while the
pass lasts, and counts a withheld team's issues. A copy outside what was listed whole
stands at its own address, so `source_sync.retire_absent` retires only what a whole
listing lacks and a lookup reports gone: not found, trashed, or in no team the turn
reads; an archived one stays. A listed id with no copy, or changed after its copy, is
fetched again. A copy whose team or data set the source no longer reads is retired with
its removal record, unless a hold covers it.
"""

from __future__ import annotations

import functools
import hashlib
import itertools
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from server.auth.directory import ClassificationUnavailable
from server.clients import linear
from server.clients._checked_access import Credential
from server.core.datetimes import parse_iso_aware, utc_now
from server.core.errors import ChecksRequiredError, ValidationError
from server.identity.app import namespace_classification
from server.knowledge.app import document_removals, document_state, legal_holds, native_write
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import kinds, source_fields
from server.knowledge.domain.discussion import DOCUMENT_MAX_BYTES, ItemMeta
from server.knowledge.domain.kinds import linear as kind
from server.knowledge.domain.legal_holds import HoldsUnreadable
from server.knowledge.domain.sources import (
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    home,
    item_data_sets,
    json_object,
)
from server.settings import settings

log = logging.getLogger("loom.knowledge.source_sync")

TEAM_REMOVALS_PER_TURN = 500  # not a setting: one turn's removal slice
ORG, TEAMS, STREAMS, SETS = kind.ORG_STATE, kind.TEAMS_STATE, kind.STREAMS_STATE, kind.SETS_STATE
OK, PRIVATE, NOT_VISIBLE, ARCHIVED = (
    kind.TEAM_OK,
    kind.TEAM_PRIVATE,
    kind.TEAM_NOT_VISIBLE,
    kind.TEAM_ARCHIVED,
)
_READ = (OK, ARCHIVED)
_CUSTOMER_REQUESTS = "customer_requests"
CLASSIFICATION_UNREAD = "classification_unread"

Page = Callable[[str, str], Awaitable[tuple[list[dict[str, Any]], str]]]


@dataclass
class _Turn:
    """One turn's reads and counts."""

    src: KnowledgeSource
    key: Credential
    run: sync.Pass
    result: sync.TurnResult
    org_id: str = ""
    teams: dict[str, dict[str, str]] = field(default_factory=dict)
    streams: dict[str, dict[str, str]] = field(default_factory=dict)
    sets: dict[str, dict[str, str]] = field(default_factory=dict)
    copies: list[dict[str, str]] = field(default_factory=list)
    stored: dict[str, dict[str, str]] = field(default_factory=dict)
    # The teams whose issues the turn reads: visible, public and named for issues.
    readable: list[str] = field(default_factory=list)
    reading: frozenset[str] = frozenset()  # the same, for a lookup
    handled: set[str] = field(default_factory=set)  # the ids `sync_item` saw this turn
    wrote: dict[str, set[str]] = field(default_factory=dict)  # container -> ids written
    gone: set[str] = field(default_factory=set)  # the addresses removed for privacy
    written: int = 0
    deferred: set[str] | None = None  # the source's addresses a hold deferred, read once


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """Read the teams, remove what turned private, read every stream, list every id on a
    full turn, and retire what the source no longer reads; the turn's state goes into the
    sync state whatever its ending."""
    detail = json_object(state.get("detail", ""))
    result = sync.TurnResult()
    result.full = bool(detail.get("full")) or sync.full_due(detail)
    sync.start_waits(result, detail)
    try:
        key = await source_ops.credential_for(src, deadline=run.budget.stop_after)
    except (ValidationError, TimeoutError):
        result.fail("credential_invalid", "the source connection is unavailable")
        return result
    if not key:
        # Fail closed: a credential that no longer opens is never read as "no auth".
        result.fail("credential_invalid", "the stored credential no longer opens; rotate it")
        return result
    t = _Turn(src, key, run, result)
    t.streams = _entries(detail.get(STREAMS))
    t.sets = _entries(detail.get(SETS))
    try:
        t.org_id = str(detail.get(ORG) or "") or await linear.organization_id(key)
        listed = await linear.teams(key, kind.team_ids(src))
    except linear.LinearError as e:
        _failed(t, e)
        return result
    t.stored = await sync.stored_copies_with_room(src, result)
    t.copies = list(result.copies or ())
    t.teams = _teams(src, listed, _entries(detail.get(TEAMS)), t.copies)
    t.readable = [i for i in _issue_teams(src, t.teams) if t.teams[i]["status"] in _READ]
    t.reading = frozenset(t.readable)
    try:
        for team_id, entry in t.teams.items():
            if entry["status"] == PRIVATE:
                await _privacy_remove(t, team_id)
        if await _read_streams(t) and result.full:
            await _full_listing(t)
        await _retire_dropped(t)
    finally:
        _record(t)
    return result


def _entries(raw: Any) -> dict[str, dict[str, str]]:
    """A stored map of entries, each a map of strings; anything else reads as none."""
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): {str(f): str(v) for f, v in entry.items()}
        for k, entry in raw.items()
        if isinstance(entry, dict)
    }


def _teams(
    src: KnowledgeSource,
    listed: list[dict[str, Any]],
    stored: Mapping[str, dict[str, str]],
    copies: list[dict[str, str]],
) -> dict[str, dict[str, str]]:
    """Each team's entry from this turn's listing: a team item the listing lacks is not
    visible and keeps what its entry held, as does a workspace's team while copies hold
    it. A team whose issues the turn does not read loses its settled stream."""
    found = {str(n["id"]): n for n in listed}
    wanted = kind.team_ids(src)
    if wanted is None:
        held = {c.get("source_container", "") for c in copies}
        wanted = list(found) + [i for i in stored if i not in found and i in held]
    teams: dict[str, dict[str, str]] = {}
    for team_id in wanted:
        entry = dict(stored.get(team_id) or {})
        node = found.get(team_id)
        if node is None:
            entry["status"] = NOT_VISIBLE
        else:
            private = kind.team_private(node.get("visibility"))
            entry.update(
                name=str(node.get("name") or ""),
                key=str(node.get("key") or ""),
                private="1" if private else "",
                status=PRIVATE if private else ARCHIVED if node.get("archivedAt") else OK,
            )
        entry.setdefault("name", "")
        entry.setdefault("key", "")
        entry.setdefault("private", "")
        entry.setdefault("withheld", "")
        entry.setdefault("listed_at", "")
        if entry["status"] not in _READ:
            entry.pop("settled", None)
        teams[team_id] = entry
    return teams


def _issue_teams(src: KnowledgeSource, teams: Mapping[str, dict[str, str]]) -> list[str]:
    """The source's teams whose items name issues, in the source's order."""
    named = kind.issue_teams(src)
    return list(teams) if named is None else [i for i in named if i in teams]


def _sets_of(src: KnowledgeSource) -> dict[str, tuple[str, ...]]:
    """{team id: the data sets its item names}; the workspace item's under '*'."""
    found: dict[str, tuple[str, ...]] = {}
    for item in src.items:
        if item.get("type") == "workspace":
            found["*"] = item_data_sets(item)
        elif item.get("type") == "team" and item.get("id"):
            found[str(item["id"])] = item_data_sets(item)
    return found


def _set_teams(t: _Turn, data_set: str) -> list[str]:
    """The visible, public teams whose items name `data_set`."""
    sets = _sets_of(t.src)
    return [
        i
        for i, entry in t.teams.items()
        if entry["status"] in _READ and data_set in sets.get("*", sets.get(i, ()))
    ]


def _failed(t: _Turn, e: linear.LinearError) -> str:
    """A failed read: `stop` for a rate limit or a refused credential, which end the
    turn, else `failed` (the turn fails and reads on)."""
    if isinstance(e, linear.RateLimited):
        t.result.fail("rate_limited", "rate_limited")
        return "stop"
    if isinstance(e, linear.CredentialRefused):
        t.result.fail("credential_invalid", "the tracker refused the credential; rotate it")
        return "stop"
    t.result.fail("failed", sync.client_error(e))
    return "failed"


def _cut(t: _Turn) -> bool:
    """Whether the pass's bound stops the turn here (marked)."""
    if bound := t.run.cut_by():
        t.result.mark(sync.TurnMark.PASS_BOUND, bound=bound)
        return True
    return False


def _later(*stamps: str) -> str:
    """The latest of `stamps` read as times; '' when none reads as one."""
    timed = [(at, s) for s in stamps if (at := parse_iso_aware(s)) is not None]
    return max(timed)[1] if timed else ""


def _skewed_now() -> str:
    return sync.stamp_of(utc_now() - timedelta(seconds=sync.STAMP_SKEW_S))


# Streams.


async def _read_streams(t: _Turn) -> bool:
    """Read each issue stream, then each other data set's; False when the turn stopped."""
    base = "*" if kind.team_ids(t.src) is None else "teams"
    settled = [i for i in t.readable if t.teams[i].get("settled")]
    scopes = ([(base, settled)] if settled else []) + [
        (f"team:{i}", [i]) for i in t.readable if not t.teams[i].get("settled")
    ]
    t.streams = {name: t.streams.get(name) or {} for name, _ in scopes}
    for name, team_ids in scopes:
        if _cut(t):
            return False
        if not t.streams[name]:
            # A new stream reads its issues whole, comments and all: only later comment
            # changes need its comment stream.
            t.streams[name]["stamp_comments"] = _skewed_now()
        out = await _scope(t, t.streams[name], team_ids)
        if out == "stop":
            return False
        if out == "done" and name.startswith("team:") and t.streams[name].get("stamp_issues"):
            _settle(t, team_ids[0], base)
    wanted = [d for d in kind.data_sets(t.src) if d != "issues"]
    t.sets = {d: t.sets.get(d) or {} for d in wanted}
    for data_set in wanted:
        if _cut(t):
            return False
        if data_set == _CUSTOMER_REQUESTS and not await _restricted(t):
            continue
        if await _data_set(t, data_set) == "stop":
            return False
    return True


def _settle(t: _Turn, team_id: str, base: str) -> None:
    """A team's own stream ended: it joins the shared stream, whose stamps go back to the
    team's when those are older, so no change between them is missed."""
    own = t.streams.pop(f"team:{team_id}")
    shared = t.streams.get(base)
    if shared is None:
        t.streams[base] = {k: own[k] for k in ("stamp_issues", "stamp_comments") if k in own}
    else:
        for k in ("stamp_issues", "stamp_comments"):
            shared[k] = min(shared.get(k, ""), own.get(k, ""))
        _forget_run(shared)  # its filter changes: a cursor of the old one is no good
    t.teams[team_id]["settled"] = "1"


def _forget_run(state: dict[str, str]) -> None:
    for k in ("cursor", "top", "waited"):
        state.pop(k, None)


async def _stream(
    t: _Turn,
    state: dict[str, str],
    stamp_key: str,
    page: Page,
    handle: Callable[[dict[str, Any]], Awaitable[str]],
) -> str:
    """Read one newest-first stream from where its run stopped: `done` once its last page
    was handled, `failed` when a page could not be read (the run starts over next turn),
    `stop` when the turn must stop, the cursor of the page being read kept. Its stamp moves
    when a run ends with nothing waiting."""
    stamp = state.get(stamp_key, "")
    since = stamp if sync.valid_stamp(stamp) else ""
    after = state.get("cursor", "")
    while True:
        if _cut(t):
            return "stop"
        started = utc_now()
        try:
            nodes, cursor = await page(since, after)
        except linear.LinearError as e:
            _forget_run(state)
            return _failed(t, e)
        if not after:
            # The run's first page holds its newest change; a run starting over waits anew.
            newest = _later(*(str(n.get("updatedAt") or "") for n in nodes))
            state["top"] = sync.capped(newest, started) if nodes else _skewed_now()
            state.pop("waited", None)
        for node in nodes:
            out = await handle(node)
            if out == "stop":
                state["cursor"] = after
                return "stop"
            if out == "waited":
                state["waited"] = "1"
        if not cursor:
            break
        after = state["cursor"] = cursor
    if not state.get("waited") and state.get("top"):
        state[stamp_key] = max(state["top"], since)
    _forget_run(state)
    return "done"


async def _scope(t: _Turn, state: dict[str, str], team_ids: list[str]) -> str:
    """One issue stream over `team_ids`, after its comment stream: `done`, `failed` or
    `stop`, as `_stream` answers for its issues."""
    out, hints, top = await _hints(t, state, team_ids)
    if out == "stop":
        return out
    waited = False

    async def handle(node: dict[str, Any]) -> str:
        nonlocal waited
        hint = hints.pop(str(node["id"]), "")
        done = await _issue(t, node, hint)
        waited = waited or (done == "waited" and bool(hint))
        return done

    def page(since: str, after: str) -> Awaitable[tuple[list[dict[str, Any]], str]]:
        return linear.issue_page(t.key, kind.issue_filter(team_ids, since), after)

    issues = await _stream(t, state, "stamp_issues", page, handle)
    if issues == "stop":
        return issues
    for batch in itertools.batched(sorted(hints), linear.PAGE_SIZE):
        # Issues a comment names that the issue stream did not list.
        if _cut(t):
            return "stop"
        try:
            nodes, _ = await linear.issue_page(t.key, kind.ids_filter(batch))
        except linear.LinearError as e:
            return _failed(t, e)
        for node in nodes:
            done = await _issue(t, node, hints.get(str(node["id"]), ""))
            if done == "stop":
                return done
            waited = waited or done == "waited"
    if out == "done" and not waited and top:
        state["stamp_comments"] = max(top, state.get("stamp_comments", ""))
    return issues


async def _hints(
    t: _Turn, state: dict[str, str], team_ids: list[str]
) -> tuple[str, dict[str, str], str]:
    """The comment stream of `team_ids` since the stream's comment stamp, read whole:
    `done`, `failed` or `stop`; {issue id: its comments' latest change}; and where the
    comment stamp moves once every issue named is handled."""
    since = state.get("stamp_comments", "")
    if not sync.valid_stamp(since):
        since = state["stamp_comments"] = _skewed_now()
    hints: dict[str, str] = {}
    top, after = "", ""
    while True:
        if _cut(t):
            return "stop", {}, ""
        started = utc_now()
        try:
            nodes, cursor = await linear.comment_page(
                t.key, kind.comment_filter(team_ids, since), after
            )
        except linear.LinearError as e:
            return _failed(t, e), {}, ""
        times = [str(n.get("updatedAt") or "") for n in nodes]
        if not after:
            top = sync.capped(_later(*times), started) if nodes else _skewed_now()
        for node, at in zip(nodes, times, strict=True):
            issue = node.get("issue")
            issue_id = str(issue.get("id") or "") if isinstance(issue, dict) else ""
            if linear.valid_id(issue_id):
                hints[issue_id] = _later(hints.get(issue_id, ""), at)
        if not cursor:
            return "done", hints, top
        after = cursor


async def _issue(t: _Turn, node: dict[str, Any], hint: str) -> str:
    """Handle one listed issue through `sync.sync_item`: `ok`, `waited` or `stop`. An issue
    of a team the turn does not read, or one in the trash, is left out."""
    team = node.get("team")
    team_id = str(team.get("id") or "") if isinstance(team, dict) else ""
    if team_id not in t.reading or node.get("trashed"):
        return "ok"
    node_id = str(node["id"])
    uri = kind.address(t.org_id, "issue", node_id)
    prior = t.stored.get(node_id)
    # A stored revision a comment moved past the issue's own time stays its revision.
    held = prior["source_revision"] if prior and prior["source_uri"] == uri else ""
    f = {
        "id": node_id,
        "name": f"{node.get('identifier') or ''} {node.get('title') or ''}".strip(),
        "modifiedTime": kind.revision_of(node, _later(hint, held)),
        "webViewLink": str(node.get("url") or ""),
    }
    meta = ItemMeta(
        item_id=node_id,
        address=uri,
        item_type=kind.ISSUE_TYPE,
        item_time=parse_iso_aware(node.get("updatedAt")),
        title=f["name"],
    )

    async def write() -> str:
        return await _write_issue(t, node, f, team_id)

    return await _item(t, f, uri, prior, write, kind.ADDRESS_PREFIX, meta)


async def _item(
    t: _Turn,
    f: dict[str, Any],
    uri: str,
    prior: dict[str, str] | None,
    write: Callable[[], Awaitable[str]],
    prefix: str,
    meta: ItemMeta,
) -> str:
    """`sync.sync_item` for one listed node: `ok`, `waited` (its write waits, so no stamp
    passes it) or `stop`."""
    outcome = ""

    async def fetch_and_write() -> str:
        nonlocal outcome
        outcome = await write()
        return outcome

    t.result.documents_seen += 1
    t.handled.add(str(f["id"]))
    if not await sync.sync_item(
        t.src, f, uri, prior, t.run, t.result, fetch_and_write, address_prefix=prefix, meta=meta
    ):
        return "stop"
    return "waited" if outcome == "waiting" else "ok"


async def _write_issue(t: _Turn, node: dict[str, Any], f: dict[str, Any], team_id: str) -> str:
    """Read every comment of an issue, compose it and write it: `written`, `skipped`,
    `waiting`, `given_up`, `held` or `stop`, as `sync.sync_item` expects."""
    try:
        comments = await linear.issue_comments(t.key, str(node["id"]))
    except linear.LinearError as e:
        return _fetch_failed(t, f, e)
    doc = kind.issue_document(
        t.org_id, node, comments, revision=f["modifiedTime"], max_bytes=DOCUMENT_MAX_BYTES
    )
    if doc is None:
        return sync.counted(t.result, False)
    if doc.counts.get("cut_comments"):
        t.result.comments_cut += 1
    extra = {
        source_fields.SOURCE_CONTAINER: team_id,
        source_fields.SOURCE_COMMENT_COUNT: sum(1 for c in comments if not c.get("archivedAt")),
    }
    return await _write(t, f, doc, extra)


def _fetch_failed(t: _Turn, f: dict[str, Any], e: linear.LinearError) -> str:
    """A node's fetch failed: a rate limit or a refused credential stops the turn, a node
    over the bound or gone since the listing is given up on its revision, a refusal too,
    and anything else waits."""
    if isinstance(e, (linear.RateLimited, linear.CredentialRefused)):
        return _failed(t, e)
    if isinstance(e, (linear.TooLarge, linear.NotFound)) or e.refused:
        return sync.give_up(f, t.result, e.reason)
    return sync.wait(f, t.result, e.reason, sync.client_error(e))


async def _write(
    t: _Turn, f: dict[str, Any], doc: kinds.NativeDocument, extra: dict[str, Any]
) -> str:
    await sync.require_current(t.src)
    try:
        out = await native_write.write_native(t.src, doc, extra_metadata=extra)
    except ChecksRequiredError as e:
        return sync.hold_for_checks(f, t.result, e)
    except ValidationError as e:
        # The write refuses this node whatever the pass: it will not go through.
        code = e.to_detail().get("code") or "invalid"
        return sync.give_up(f, t.result, f"write_refused:{code}")
    except Exception as e:  # noqa: BLE001 — one document's write must not stop the others
        log.warning("knowledge_source_sync: writing %s failed: %s", f["id"], type(e).__name__)
        return sync.wait(f, t.result, f"write_failed:{type(e).__name__}", type(e).__name__)
    if out == "written":
        t.written += 1
        t.wrote.setdefault(str(extra[source_fields.SOURCE_CONTAINER]), set()).add(str(f["id"]))
    return sync.counted(t.result, out == "written")


async def _restricted(t: _Turn) -> bool:
    """Whether customer requests are read this turn: the namespace is restricted. One that
    is not has their copies removed for privacy; an unread classification reads none and
    removes none."""
    try:
        if await namespace_classification.is_restricted(t.src.org, t.src.namespace):
            return True
    except ClassificationUnavailable:
        t.result.note = t.result.note or CLASSIFICATION_UNREAD
        return False
    await _privacy_remove(t, _CUSTOMER_REQUESTS)
    return False


async def _data_set(t: _Turn, data_set: str) -> str:
    """One data set's stream over the visible teams whose items name it: `done`, `failed`
    or `stop`. A change of those teams reads the data set from the start again."""
    state = t.sets[data_set]
    team_ids = _set_teams(t, data_set)
    scope = hashlib.sha256(",".join(sorted(team_ids)).encode()).hexdigest()[:16]
    if state.get("scope") != scope:
        state.clear()
        state["scope"] = scope
    if not team_ids:
        return "done"

    def page(since: str, after: str) -> Awaitable[tuple[list[dict[str, Any]], str]]:
        return linear.set_page(t.key, data_set, kind.set_filter(data_set, team_ids, since), after)

    async def handle(node: dict[str, Any]) -> str:
        return await _set_node(t, data_set, node)

    return await _stream(t, state, "stamp", page, handle)


async def _set_node(t: _Turn, data_set: str, node: dict[str, Any]) -> str:
    """Handle one node of a data set other than issues: `ok`, `waited` or `stop`."""
    if node.get("trashed"):
        return "ok"
    node_id = str(node["id"])
    revision = str(node.get("updatedAt") or "")
    doc: kinds.NativeDocument | None = None
    if data_set == "documents":
        file = kind.project_document_file(node)
        uri, name, prefix = file["uri"], file["name"], "https://"
    else:
        doc = kind.SET_DOCUMENTS[data_set](t.org_id, node, revision=revision)
        uri, name, prefix = doc.source_uri, doc.title, kind.ADDRESS_PREFIX
    link = str(node.get("url") or "")
    f = {"id": node_id, "name": name, "modifiedTime": revision, "webViewLink": link}
    meta = ItemMeta(
        item_id=node_id,
        address=uri,
        item_type="",
        item_time=parse_iso_aware(revision),
        title=name,
    )

    async def write() -> str:
        found = doc
        if found is None:
            try:
                fetched = await linear.document(
                    t.key, node_id, max_bytes=int(settings.knowledge_source_sync_max_file_bytes)
                )
            except linear.LinearError as e:
                return _fetch_failed(t, f, e)
            found = kind.project_doc(node, str(fetched.get("content") or ""), revision=revision)
        return await _write(t, f, found, {source_fields.SOURCE_CONTAINER: data_set})

    return await _item(t, f, uri, t.stored.get(node_id), write, prefix, meta)


# The full listing.


async def _full_listing(t: _Turn) -> None:
    """List every id of each team whose issues were read whole and of each data set read
    whole, oldest listing first while the pass lasts; retire the copies a whole listing
    lacks and a lookup reports gone, and fetch the listed ids whose copy is missing or
    older. A withheld team's ids are counted alone."""
    listed: dict[str, str] = {}
    whole: set[str] = set()
    again: dict[str, list[str]] = {}  # container -> the ids to fetch again
    teams = [
        i
        for i in _issue_teams(t.src, t.teams)
        if t.teams[i]["status"] == PRIVATE or t.teams[i].get("settled")
    ]
    teams.sort(key=lambda i: t.teams[i]["listed_at"])
    for team_id in teams:
        out, nodes = await _ids(t, functools.partial(linear.issue_id_page, t.key, team_id))
        if out == "stop":
            return
        if out == "failed":
            continue  # this team's copies stand at their own addresses
        entry = t.teams[team_id]
        entry["listed_at"] = utc_now().isoformat()
        if entry["status"] == PRIVATE:
            entry["withheld"] = str(len(nodes))
            continue
        entry["withheld"] = "0"
        whole.add(team_id)
        for node in nodes:
            if node.get("trashed"):
                continue
            node_id = str(node["id"])
            listed[node_id] = kind.address(t.org_id, "issue", node_id)
            if _stale(t, node, listed[node_id]):
                again.setdefault(team_id, []).append(node_id)
    for data_set, state in t.sets.items():
        team_ids = _set_teams(t, data_set)
        if not team_ids or not state.get("stamp"):
            continue
        filter = kind.set_filter(data_set, team_ids)
        out, nodes = await _ids(t, functools.partial(linear.set_id_page, t.key, data_set, filter))
        if out == "stop":
            return
        if out == "failed":
            continue
        state["listed_at"] = utc_now().isoformat()
        whole.add(data_set)
        for node in nodes:
            node_id = str(node["id"])
            prior = t.stored.get(node_id)
            if data_set == "documents":
                # A document's address is its link, which the id listing lacks: a copy
                # stands at its own address, and only its absence counts.
                listed[node_id] = prior["source_uri"] if prior else ""
            else:
                listed[node_id] = kind.address(t.org_id, kind.ADDRESS_KIND[data_set], node_id)
            if _stale(t, node, listed[node_id]):
                again.setdefault(data_set, []).append(node_id)
    if not whole:
        return
    for copy in t.copies:
        if copy["source_container"] not in whole:
            listed.setdefault(copy["file_id"], copy["source_uri"])
    containers = {c["file_id"]: c["source_container"] for c in t.copies}

    async def gone(file_id: str) -> bool | None:
        return await _gone(t, file_id, containers.get(file_id, ""))

    await sync.retire_absent(t.src, listed, gone, t.run, t.result)
    await _fetch_again(t, again)


async def _ids(
    t: _Turn, page: Callable[[str], Awaitable[tuple[list[dict[str, Any]], str]]]
) -> tuple[str, list[dict[str, Any]]]:
    """Every node of an id listing, a page at a time while the pass lasts, and `done`;
    `failed` (recorded) when it could not be read whole, `stop` when the turn must stop."""
    nodes: list[dict[str, Any]] = []
    seen: set[str] = set()
    after = ""
    while True:
        if _cut(t):
            return "stop", []
        try:
            found, after = await page(after)
        except linear.LinearError as e:
            return _failed(t, e), []
        nodes.extend(found)
        if not after:
            return "done", nodes
        if after in seen:
            t.result.fail("failed", "the tracker repeated a listing's cursor")
            return "failed", []
        seen.add(after)


def _stale(t: _Turn, node: Mapping[str, Any], uri: str) -> bool:
    """Whether a listed node is fetched again: the turn did not handle it, and it has no
    copy at `uri`, or one older than its listed change."""
    node_id = str(node["id"])
    if node_id in t.handled:
        return False
    prior = t.stored.get(node_id)
    if prior is None or (uri and prior["source_uri"] != uri):
        return True
    return (
        _later(str(node.get("updatedAt") or ""), prior["source_revision"])
        != (prior["source_revision"])
    )


async def _gone(t: _Turn, file_id: str, container: str) -> bool | None:
    """Whether the tracker says a copy's node is gone: not found, in the trash, or an issue
    in no team the turn reads. An archived one stays. A lookup that fails retires nothing;
    None after a rate limit or a refused credential, which stops the lookups."""
    if not linear.valid_id(file_id):
        return False  # not an id the tracker could be asked about: no evidence
    try:
        if container in kind.OTHER_SETS:
            node = await linear.set_state(t.key, container, file_id)
        else:
            node = await linear.issue_state(t.key, file_id)
    except linear.NotFound:
        return True
    except linear.LinearError as e:
        return None if _failed(t, e) == "stop" else False
    if node.get("trashed"):
        return True
    if container in kind.OTHER_SETS:
        return False
    team = node.get("team")
    return (str(team.get("id") or "") if isinstance(team, dict) else "") not in t.reading


async def _fetch_again(t: _Turn, again: Mapping[str, list[str]]) -> None:
    """Fetch by id, a page at a time, the listed nodes whose copy is missing or older, and
    write them as a stream's are."""
    for container, ids in again.items():
        for batch in itertools.batched(ids, linear.PAGE_SIZE):
            if _cut(t):
                return
            try:
                if container in kind.OTHER_SETS:
                    nodes, _ = await linear.set_page(t.key, container, kind.ids_filter(batch))
                else:
                    nodes, _ = await linear.issue_page(t.key, kind.ids_filter(batch))
            except linear.LinearError as e:
                if _failed(t, e) == "stop":
                    return
                continue
            for node in nodes:
                if container in kind.OTHER_SETS:
                    done = await _set_node(t, container, node)
                else:
                    done = await _issue(t, node, "")
                if done == "stop":
                    return


# Removals.


async def _privacy_remove(t: _Turn, container: str) -> None:
    """Hand the live copies of `container` (a team that turned private, or customer
    requests in a namespace no longer restricted) to the privacy removal, unheld first,
    `TEAM_REMOVALS_PER_TURN` a turn; a held one is deferred once. Unread holds or heads
    remove nothing this turn."""
    uris = [c["source_uri"] for c in t.copies if c["source_container"] == container]
    if not uris:
        return
    held = await sync.turn_holds(t.src, t.result)
    if held is None:
        return
    namespace = home(t.src)[0]
    try:
        if t.deferred is None:
            t.deferred = await document_removals.deferred_uris(
                t.src.org, namespace, source_name=t.src.name
            )
        uris = [u for u in uris if u not in t.deferred]
        heads = await document_state.head_facts(t.src.org, namespace, uris)
    except Exception as e:  # noqa: BLE001 — an unread head decides nothing; the next turn hands them
        log.warning("linear source %s: heads unread: %s", t.src.source_id, type(e).__name__)
        return
    live = [u for u in uris if (h := heads.get(u)) is not None and not h.deleted]
    live.sort(key=lambda u: bool(held.covers(t.src.name, u)))
    if not live:
        return
    res = await document_removals.privacy_remove(
        t.src.org,
        namespace,
        live[:TEAM_REMOVALS_PER_TURN],
        cause="channel_change",
        source=t.src,
        pass_id=t.run.pass_id,
        actor=SYNC_WORKER_ACTOR,
        held=held,
        decided=document_removals.decided_for(t.src, "scope_change"),
    )
    t.result.removed += len(res.removed)
    t.result.deferred += len(res.deferred)
    t.result.addresses_touched.update(res.removed)
    t.gone.update(res.removed)


async def _retire_dropped(t: _Turn) -> None:
    """Retire, with their removal records, the copies whose team or data set the source no
    longer reads: an item removed, or its data sets narrowed. A held copy stays until the
    first turn after its release; unread holds retire nothing. A private team's copies are
    the privacy removal's."""
    sets, named = kind.data_sets(t.src), kind.issue_teams(t.src)

    def reads(container: str) -> bool:
        if container in kind.DATA_SETS:
            return container in sets
        if t.teams.get(container, {}).get("status") == PRIVATE:
            return True  # the privacy removal's
        return bool(container) and (named is None or container in named)

    uris = [
        c["source_uri"]
        for c in t.copies
        if c["source_uri"] not in t.result.addresses_touched and not reads(c["source_container"])
    ]
    if not uris:
        return
    held = await sync.turn_holds(t.src, t.result)
    if held is None:
        return
    try:
        holding = await legal_holds.held_documents(t.src.org, home(t.src)[0], uris, held=held)
    except HoldsUnreadable as e:
        log.warning("linear source %s: heads unread, nothing retired: %s", t.src.source_id, e)
        return
    retired, _ = await sync.retire_within(
        t.src,
        [u for u in uris if u not in holding],
        cause="store_retired",
        decided=document_removals.decided_for(t.src, "scope_change"),
        run=t.run,
    )
    t.result.removed += retired


def _record(t: _Turn) -> None:
    """The turn's state into the sync state, and one log line of counts."""
    if t.org_id:
        t.result.kind_state[ORG] = t.org_id
    held: dict[str, set[str]] = {}
    for c in t.copies:
        if c["source_uri"] not in t.gone:
            held.setdefault(c["source_container"], set()).add(c["file_id"])
    for team_id, entry in t.teams.items():
        entry["documents"] = str(len(held.get(team_id, set()) | t.wrote.get(team_id, set())))
    t.result.kind_state[TEAMS] = t.teams
    t.result.kind_state[STREAMS] = t.streams
    t.result.kind_state[SETS] = t.sets
    stamps = [s.get("stamp_issues", "") for s in t.streams.values()]
    stamps += [s.get("stamp", "") for s in t.sets.values()]
    t.result.newest = max((s for s in stamps if sync.valid_stamp(s)), default="")
    log.info(
        "linear teams turn %s/%s: written=%d withheld=%d removed=%d",
        t.src.namespace,
        t.src.name,
        t.written,
        sum(entry["status"] == PRIVATE for entry in t.teams.values()),
        t.result.removed,
    )


__all__ = ["TEAM_REMOVALS_PER_TURN", "turn"]
