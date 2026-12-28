"""The `linear` kind: a project tracker's projects' documents, or its teams' (or the whole
workspace's) issues with their comments, projects, project updates, project documents and,
when named, customer requests. Pure: no I/O. The client is `server.clients.linear` and the
turns `server.knowledge.app.source_sync_linear` and `source_sync_linear_teams`.

An issue, a project, a project update and a customer request each live at
`linear://<organization>/<kind>/<id>`, which a move between the source's teams keeps; a
project document lives at its own link, as a project item's documents do. An issue is one
discussion document whose turns are its body, its comments and the field changes of its
history (`issue_event_fields`: status and assignee unless set), each author keyed by the
tracker's user id, and its revision is its change time, joined by the digest of those
fields once they are not the default, so a changed list writes every issue again; the
other data sets are plain documents that name people by display name alone. A team's
privacy is read from its `visibility`, and anything but `public` is private: a private
team's issues are left out and counted, unless the source was added to read them
(`private_teams`): for each team's members, in the namespace's mirror, or for every
reader of the namespace, which a person attests (`private_teams_attested`). An archived
issue is kept, marked archived, or retired (`archived`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal

from server.core.datetimes import parse_iso_aware, utc_now
from server.knowledge.domain.access_list import UNREAD, AccessList
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    AuthorKind,
    Keyed,
    KindLag,
    KindSpec,
    NativeDocument,
    OptionSpec,
    answer_attested,
    attestation_parser,
    by_item_id,
    capabilities,
    last_complete,
    parse_private_access,
)
from server.knowledge.domain.kinds.issues import (
    EVENT_FIELDS,
    NO_HISTORY,
    IgnoreLists,
    IssueComment,
    IssueEvent,
    IssueHistory,
    IssueRecord,
    compose_issue,
    default_event_fields,
    event_fields_option,
)
from server.knowledge.domain.linear_address import ADDRESS_PREFIX
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import (
    ITEM_FIELDS,
    LINEAR_DATA_SETS,
    LINEAR_LIFECYCLE_MIGRATION,
    MIRRORED_ACCESS,
    TRACKER_ID_RE,
    KnowledgeSource,
    item_data_sets,
    item_ids,
    names_teams,
    private_access,
)

# The data sets a turn reads besides issues, each by its own stream.
OTHER_SETS: Final = LINEAR_DATA_SETS[1:]
ISSUE_TYPE: Final = "issue_thread"
TEAM_TAG, PROJECT_TAG, STATE_TAG, LABEL_TAG, PRIORITY_TAG = (
    "team:",
    "project:",
    "state:",
    "label:",
    "priority:",
)
# The sync-state keys of a team or workspace source's turn: the credential's organization,
# each team's entry, each issue stream's stamps, each other data set's, those of the
# stream of issues that left the teams the source reads, and where each removal's next
# page of addresses starts.
ORG_STATE, TEAMS_STATE, STREAMS_STATE, SETS_STATE, MOVES_STATE, REMOVALS_STATE = (
    "linear_org",
    "linear_teams",
    "linear_streams",
    "linear_sets",
    "linear_moves",
    "linear_removals",
)
# A team's status: its issues are read (ok, archived: `TEAM_READ`), withheld (private) or
# unknown.
TEAM_OK, TEAM_PRIVATE, TEAM_NOT_VISIBLE, TEAM_ARCHIVED = (
    "ok",
    "private_withheld",
    "not_visible",
    "archived",
)
TEAM_READ: Final = (TEAM_OK, TEAM_ARCHIVED)
# A team entry's mark once the team's own issue stream ended and it joined the source's
# shared stream: its issues were read whole.
TEAM_SETTLED: Final = "settled"


def team_held(status: str, private: bool) -> bool:
    """Whether a source keeps a team's issues for the readers of its namespace
    (`catalog_card.private_item`'s `held`): a public team's, and a private team's whose
    issues it reads (ok or archived); not a private team's it withholds or no longer sees,
    which a listing shows to an admin alone."""
    return not private or status in TEAM_READ


AddressKind = Literal["issue", "project", "project-update", "customer-request"]
# The address kind each data set's copies live under; documents live at their own link.
ADDRESS_KIND: Final[Mapping[str, AddressKind]] = {
    "issues": "issue",
    "projects": "project",
    "project_updates": "project-update",
    "customer_requests": "customer-request",
}
_ADDRESS_RE = re.compile(
    r"linear://([^/]+)/(issue|project|project-update|customer-request)/([0-9a-f-]{36})"
)
# How a project update reports its health, as its text says it.
_HEALTH = {"onTrack": "on track", "atRisk": "at risk", "offTrack": "off track"}


@dataclass(frozen=True, slots=True)
class LinearAddress:
    organization: str
    kind: AddressKind
    node_id: str


def address(organization: str, kind: AddressKind, node_id: str) -> str:
    """`linear://<organization>/<kind>/<id>`."""
    return f"{ADDRESS_PREFIX}{organization}/{kind}/{node_id}"


def team_origin(organization: str, team_id: str) -> str:
    """`linear://<organization>/team/<id>`: the origin of the list a team's issue copies
    carry (`AccessList.origin`). No copy is stored there."""
    return f"{ADDRESS_PREFIX}{organization}/team/{team_id}"


def parse_address(uri: str) -> LinearAddress | None:
    """The parts of a `linear://` address; None for any other."""
    found = _ADDRESS_RE.fullmatch(uri)
    if found is None:
        return None
    kind: AddressKind = found[2]  # type: ignore[assignment]  # the pattern's alternatives
    return LinearAddress(found[1], kind, found[3])


_by_item_id = by_item_id("id")


def document_id(source_uri: str, metadata: Mapping[str, Any]) -> Mapping[str, str] | None:
    """`{id}` of a copy: from its `linear://` address, else (a project document, at its
    link) its item id."""
    found = parse_address(source_uri)
    return {"id": found.node_id} if found is not None else _by_item_id(source_uri, metadata)


synced_at = last_complete


def team_private(visibility: Any) -> bool:
    """Whether a team's `visibility` keeps its issues to its members: anything but
    `public`, an absent or unknown value included, since a team read as public that is
    not would show its issues to the whole namespace."""
    return bool(visibility != "public")


def _name(person: Any, key: str = "displayName") -> str:
    return str(person.get(key) or "") if isinstance(person, Mapping) else ""


def non_human(node: Mapping[str, Any], person_key: str = "creator") -> bool:
    """Whether a node was written by an integration: its `botActor` is set, or its person
    (an issue's `creator`, a comment's `user`) is an app account."""
    person = node.get(person_key)
    return bool(node.get("botActor")) or (isinstance(person, Mapping) and person.get("app") is True)


def _at(text: Any) -> datetime:
    """A node's own time; an absent one reads as now rather than the epoch."""
    return parse_iso_aware(text) or utc_now()


def _labels(node: Mapping[str, Any]) -> tuple[str, ...]:
    labels = node.get("labels")
    nodes = labels.get("nodes") if isinstance(labels, Mapping) else None
    names = (_name(n, "name") for n in nodes or () if isinstance(n, Mapping))
    return tuple(n for n in names if n)


def _state(node: Mapping[str, Any]) -> tuple[str, str]:
    state = node.get("state")
    return _name(state, "name"), _name(state, "type")


def issue_record(
    node: Mapping[str, Any],
    comments: Sequence[Mapping[str, Any]],
    history: IssueHistory = NO_HISTORY,
) -> IssueRecord:
    """The issue as the composer reads it, with its field changes (`history_of`): each
    author named by display name, never an email, and keyed by the tracker's user id; an
    archived comment is left out."""
    creator = node.get("creator")
    state, state_type = _state(node)
    project = _name(node.get("project"), "name")
    extra = (
        ("Priority", str(node.get("priorityLabel") or "")),
        ("Project", project),
        ("Assignee", _name(node.get("assignee"))),
    )
    return IssueRecord(
        number=str(node.get("identifier") or ""),
        title=str(node.get("title") or ""),
        url=str(node.get("url") or ""),
        container_label="Team",
        container=_name(node.get("team"), "name"),
        state=f"{state} ({state_type})" if state and state_type else state,
        labels=_labels(node),
        author=_name(creator),
        author_id=_name(creator, "id"),
        author_non_human=non_human(node),
        opened_at=_at(node.get("createdAt")),
        body=str(node.get("description") or ""),
        comments=tuple(_comment(c) for c in comments if not c.get("archivedAt")),
        extra_head=tuple((k, v) for k, v in extra if v),
        events=history.events,
        events_total=history.total,
        events_more=history.more,
    )


def _comment(node: Mapping[str, Any]) -> IssueComment:
    user = node.get("user")
    return IssueComment(
        author=_name(user),
        author_id=_name(user, "id"),
        non_human=non_human(node, "user"),
        created_at=_at(node.get("createdAt")),
        url=str(node.get("url") or ""),
        body=str(node.get("body") or ""),
        hidden=False,
    )


# The tracker's priority numbers as its issues name them.
_PRIORITIES: Final[Mapping[int, str]] = MappingProxyType(
    {
        0: "No priority",
        1: "Urgent",
        2: "High",
        3: "Medium",
        4: "Low",
    }
)


def _priority(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return _PRIORITIES.get(int(value), str(value))


def _cycle(cycle: Any) -> str | None:
    if not isinstance(cycle, Mapping):
        return None
    return _name(cycle, "name") or f"Cycle {cycle.get('number')}"


def _label_names(labels: Any) -> str:
    names = (_name(n, "name") for n in labels or () if isinstance(n, Mapping))
    return ", ".join(n for n in names if n)


def _values(node: Mapping[str, Any], field_name: str) -> tuple[str | None, str | None]:
    """A history node's (from, to) of one field, each None when the node does not set it."""
    if field_name == "labels":
        removed, added = (
            _label_names(node.get("removedLabels")),
            _label_names(node.get("addedLabels")),
        )
        return (removed, added) if removed or added else (None, None)
    if field_name == "priority":
        return _priority(node.get("fromPriority")), _priority(node.get("toPriority"))
    if field_name == "title":
        before, after = node.get("fromTitle"), node.get("toTitle")
        return (
            before if isinstance(before, str) else None,
            after if isinstance(after, str) else None,
        )
    if field_name == "cycle":
        return _cycle(node.get("fromCycle")), _cycle(node.get("toCycle"))
    key, inner = {
        "status": ("State", "name"),
        "assignee": ("Assignee", "displayName"),
        "project": ("Project", "name"),
    }[field_name]
    before, after = node.get(f"from{key}"), node.get(f"to{key}")
    return (
        _name(before, inner) if isinstance(before, Mapping) else None,
        _name(after, inner) if isinstance(after, Mapping) else None,
    )


def field_changes(
    nodes: Sequence[Mapping[str, Any]], fields: Collection[str], *, issue_url: str
) -> tuple[IssueEvent, ...]:
    """The issue's history nodes as field changes, of `fields` alone: one event for each
    field a node changed (an edit of several fields is several events), in the kind's
    field order, by the node's actor keyed by the tracker's user id, or by its bot, and
    linked to the issue, as the tracker has no link of a change."""
    events: list[IssueEvent] = []
    for node in nodes:
        actor = node.get("actor")
        for field_name in EVENT_FIELDS["linear"]:
            if field_name not in fields:
                continue
            before, after = _values(node, field_name)
            if (before is None and after is None) or before == after:
                continue
            events.append(
                IssueEvent(
                    field=field_name,
                    from_value=before or "",
                    to_value=after or "",
                    actor=_name(actor) or _name(node.get("botActor"), "name"),
                    actor_id=_name(actor, "id"),
                    actor_non_human=non_human(node, "actor"),
                    at=_at(node.get("createdAt")),
                    url=issue_url,
                    event_id=str(node.get("id") or ""),
                )
            )
    return tuple(events)


def history_of(
    newest: Sequence[Mapping[str, Any]],
    oldest: Sequence[Mapping[str, Any]],
    fields: Collection[str],
    *,
    issue_url: str,
) -> IssueHistory:
    """The issue's history as a turn read it: every node (`newest`), the composer counting
    its events; or, past the read bound, the newest nodes and the `oldest`. An oldest page
    that reaches the newest nodes read completes the history; one that does not leads
    with its first event, counted as the events read with `more` set, since the nodes
    between are not read."""
    events = field_changes(newest, fields, issue_url=issue_url)
    if not oldest:
        return IssueHistory(events)
    read = {str(n.get("id") or "") for n in newest}
    unread = [n for n in oldest if str(n.get("id") or "") not in read]
    earlier = field_changes(unread, fields, issue_url=issue_url)
    if len(unread) < len(oldest):
        return IssueHistory((*earlier, *events))
    first = min(earlier, key=lambda e: (e.at, e.event_id), default=None)
    return IssueHistory(
        (*((first,) if first else ()), *events), len(events) + len(earlier), more=True
    )


def issue_tags(node: Mapping[str, Any]) -> tuple[str, ...]:
    """The issue's own tags: its team's key, its project, its state, each label and its
    priority."""
    key = _name(node.get("team"), "key")
    project = _name(node.get("project"), "name")
    state, _ = _state(node)
    priority = str(node.get("priorityLabel") or "")
    return (
        *((f"{TEAM_TAG}{key}",) if key else ()),
        *((f"{PROJECT_TAG}{project}",) if project else ()),
        *((f"{STATE_TAG}{state}",) if state else ()),
        *(f"{LABEL_TAG}{name}" for name in _labels(node)),
        *((f"{PRIORITY_TAG}{priority}",) if priority else ()),
    )


def history_digest(fields: Sequence[str]) -> str:
    """The first 8 hex of the SHA-256 of a source's history `fields`, which its issues'
    revisions carry (`revision_of`), so a changed list writes each issue again; '' for the
    kind's default, so a source that keeps it stamps the revisions it always did."""
    if tuple(fields) == default_event_fields("linear"):
        return ""
    return hashlib.sha256(json.dumps(list(fields)).encode()).hexdigest()[:8]


def digest_of(revision: str) -> str:
    """The history digest an issue's revision carries (`revision_of`); '' for none."""
    return revision.partition("#")[2]


def revision_time(revision: str) -> str:
    """The change time an issue's revision names, its history digest left out."""
    return revision.partition("#")[0]


def revision_of(node: Mapping[str, Any], hinted_at: str, digest: str = "") -> str:
    """An issue's revision: its `updatedAt`, or the later change of one of its comments
    the comment stream named, which need not move the issue's own time, then `#<digest>`
    once the source's history fields are not the default (`history_digest`). `hinted_at`
    may be a revision, whose own digest is left out."""
    updated, hinted = str(node.get("updatedAt") or ""), revision_time(hinted_at)
    seen, at = parse_iso_aware(updated), parse_iso_aware(hinted)
    stamp = hinted if seen is not None and at is not None and at > seen else updated
    return f"{stamp}#{digest}" if digest else stamp


def later(*stamps: str) -> str:
    """The latest of `stamps` read as times, a revision by the time it names; '' when
    none reads as one."""
    timed = [(at, s) for s in stamps if (at := parse_iso_aware(revision_time(s))) is not None]
    return max(timed)[1] if timed else ""


def issue_revision(
    state: Mapping[str, Any], stored: str, commented_at: str | None, digest: str = ""
) -> str:
    """The latest of the issue's own change, `stored` (the copy's revision) and, when it
    is later than `commented_at`, the change of the issue's newest comment, archived or
    not, under the source's history `digest`: the revision a turn would stamp the issue's
    copy with now, from the issue's state (`linear.issue_state`). `commented_at` is the
    newest comment change the copy recorded when it was written (`revision_of`). A turn
    reads a comment's time only off its comment stream, so an older comment moves
    nothing. A copy that recorded none (None) compares the issue's own time alone, and a
    deleted comment moves nothing: the comment reconcile finds it."""
    comments = state.get("comments")
    nodes = comments.get("nodes") if isinstance(comments, Mapping) else None
    newest = nodes[0] if isinstance(nodes, list) and nodes else None
    newest_comment_at = str(newest.get("updatedAt") or "") if isinstance(newest, Mapping) else ""
    commented_since = (
        commented_at is not None and later(newest_comment_at, commented_at) != commented_at
    )
    return revision_of(state, later(newest_comment_at if commented_since else "", stored), digest)


def _status(node: Mapping[str, Any]) -> Literal["current", "archived"]:
    return "archived" if node.get("archivedAt") else "current"


def issue_document(
    organization: str,
    node: Mapping[str, Any],
    comments: Sequence[Mapping[str, Any]],
    *,
    revision: str,
    max_bytes: int,
    history: IssueHistory = NO_HISTORY,
    events_max: int | None = None,
) -> NativeDocument | None:
    """The issue's document, titled `<identifier> <title>`, its comments and the changes of
    its `history` its turns, every participant keyed `uid:linear:<user id>`; None only
    when the composer leaves it out."""
    record = issue_record(node, comments, history)
    composed = compose_issue(
        record, IgnoreLists(), store_kind="linear", max_bytes=max_bytes, events_max=events_max
    )
    if composed is None:
        return None
    modified = parse_iso_aware(node.get("updatedAt"))
    return NativeDocument(
        source_uri=address(organization, "issue", str(node["id"])),
        item_id=str(node["id"]),
        title=f"{record.number} {record.title}",
        text=composed.text,
        link=record.url,
        tags=issue_tags(node),
        revision=revision,
        ingested_format="markdown",
        modified_at=modified,
        created_at=parse_iso_aware(node.get("createdAt")),
        author=record.author,
        author_kind="bot" if record.author_non_human else "person",
        status=_status(node),
        item_type=ISSUE_TYPE,
        turn_map=composed.turn_map(topic=record.title, item_time=modified or utc_now()),
        access=None,
        counts={
            **composed.dropped,
            "cut_comments": composed.cut_comments,
            "events_folded": composed.events_folded,
        },
    )


def _lines(*pairs: tuple[str, str]) -> str:
    return "\n".join(f"{k}: {v}" for k, v in pairs if v)


def _plain(
    node: Mapping[str, Any],
    *,
    kind: AddressKind,
    organization: str,
    title: str,
    text: str,
    tags: tuple[str, ...],
    revision: str,
    author: str = "",
    author_kind: AuthorKind = "person",
) -> NativeDocument:
    """A data set's node other than an issue, as one document with no turn map."""
    return NativeDocument(
        source_uri=address(organization, kind, str(node["id"])),
        item_id=str(node["id"]),
        title=title,
        text=text,
        link=str(node.get("url") or ""),
        tags=tags,
        revision=revision,
        ingested_format="markdown",
        modified_at=parse_iso_aware(node.get("updatedAt")),
        created_at=parse_iso_aware(node.get("createdAt")),
        author=author,
        author_kind=author_kind,
        status=_status(node),
        item_type="",
        turn_map=None,
        access=None,
        counts={},
    )


def _project_tags(name: str) -> tuple[str, ...]:
    return (f"{PROJECT_TAG}{name}",) if name else ()


def project_document(
    organization: str, node: Mapping[str, Any], *, revision: str
) -> NativeDocument:
    """A project: its name as a heading, its summary and content, then its status, lead,
    target date and milestones."""
    name = str(node.get("name") or "")
    milestones = node.get("projectMilestones")
    names = [_name(m, "name") for m in (milestones or {}).get("nodes") or () if _name(m, "name")]
    head = _lines(
        ("Status", _name(node.get("status"), "name")),
        ("Lead", _name(node.get("lead"))),
        ("Target date", str(node.get("targetDate") or "")),
        ("Milestones", ", ".join(names)),
    )
    parts = [f"# {name}", str(node.get("description") or ""), str(node.get("content") or ""), head]
    return _plain(
        node,
        kind="project",
        organization=organization,
        title=name,
        text="\n\n".join(p for p in parts if p.strip()),
        tags=_project_tags(name),
        revision=revision,
    )


def project_update_document(
    organization: str, node: Mapping[str, Any], *, revision: str
) -> NativeDocument:
    """A project update: its project, health and author over its body."""
    project = _name(node.get("project"), "name")
    author = _name(node.get("user"))
    health = str(node.get("health") or "")
    head = _lines(
        ("Project", project),
        ("Health", _HEALTH.get(health, health)),
        ("Author", author),
    )
    when = f"{_at(node.get('createdAt')):%Y-%m-%d}"
    return _plain(
        node,
        kind="project-update",
        organization=organization,
        title=f"{project} update {when}" if project else f"Project update {when}",
        text="\n\n".join(p for p in (head, str(node.get("body") or "")) if p.strip()),
        tags=_project_tags(project),
        revision=revision,
        author=author,
        author_kind="bot" if non_human(node, "user") else "person",
    )


def customer_request_document(
    organization: str, node: Mapping[str, Any], *, revision: str
) -> NativeDocument:
    """A customer request: the customer's name and what it is about (the linked issue's
    identifier or the project's name) over its body; never a customer's email or id."""
    customer = _name(node.get("customer"), "name")
    issue = _name(node.get("issue"), "identifier")
    project = _name(node.get("project"), "name")
    head = _lines(("Customer", customer), ("Issue", issue), ("Project", project))
    about = issue or project
    return _plain(
        node,
        kind="customer-request",
        organization=organization,
        title=f"Customer request: {customer or 'unnamed'}" + (f" on {about}" if about else ""),
        text="\n\n".join(p for p in (head, str(node.get("body") or "")) if p.strip()),
        tags=_project_tags(project),
        revision=revision,
    )


def project_document_file(node: Mapping[str, Any]) -> dict[str, Any]:
    """A project document as the listing item a write reads (`id`, `name`,
    `modifiedTime`, `webViewLink`, `createdTime`, `author`), with its address: its own
    link without query or fragment, as a project item's documents are stored."""
    link = str(node.get("url") or "")
    return {
        "id": str(node.get("id") or ""),
        "name": str(node.get("title") or ""),
        "modifiedTime": str(node.get("updatedAt") or ""),
        "webViewLink": link,
        "createdTime": str(node.get("createdAt") or ""),
        "author": _name(node.get("creator")),
        "uri": link.split("#", 1)[0].split("?", 1)[0],
    }


def project_doc(node: Mapping[str, Any], content: str, *, revision: str) -> NativeDocument:
    """A project document at its own link, its Markdown as the tracker serves it, marked
    archived once the tracker archived it."""
    f = project_document_file(node)
    return NativeDocument(
        source_uri=f["uri"],
        item_id=f["id"],
        title=f["name"],
        text=content,
        link=f["webViewLink"],
        tags=_project_tags(_name(node.get("project"), "name")),
        revision=revision,
        ingested_format="markdown",
        modified_at=parse_iso_aware(node.get("updatedAt")),
        created_at=parse_iso_aware(node.get("createdAt")),
        author=f["author"],
        author_kind="person",
        status=_status(node),
        item_type="",
        turn_map=None,
        access=None,
        counts={},
    )


# Each data set but issues and documents, and the document its node composes.
SET_DOCUMENTS = {
    "projects": project_document,
    "project_updates": project_update_document,
    "customer_requests": customer_request_document,
}


def _scope(team_ids: Sequence[str] | None, path: Sequence[str]) -> dict[str, Any]:
    """The filter clause naming `team_ids` at `path` (`team`, `issue.team`, ...); none for
    a workspace (None)."""
    if team_ids is None:
        return {}
    clause: dict[str, Any] = {"id": {"in": list(team_ids)}}
    for key in reversed(path):
        clause = {key: clause}
    return clause


def _since(since: str) -> dict[str, Any]:
    return {"updatedAt": {"gt": since}} if since else {}


def issue_filter(team_ids: Sequence[str] | None, since: str = "") -> dict[str, Any]:
    """The issues of `team_ids` (every team for None) changed after `since`."""
    return _scope(team_ids, ("team",)) | _since(since)


def comment_filter(team_ids: Sequence[str] | None, since: str) -> dict[str, Any]:
    """The comments on issues of `team_ids` (every team for None) changed after `since`."""
    return _scope(team_ids, ("issue", "team")) | _since(since)


def issue_comment_filter(issue_ids: Sequence[str]) -> dict[str, Any]:
    """The comments on the issues of `issue_ids`, whatever their team."""
    return {"issue": ids_filter(issue_ids)}


def outside_filter(team_ids: Sequence[str], since: str = "") -> dict[str, Any]:
    """The issues of every team but `team_ids` (every team's, when none) changed after
    `since`."""
    outside = {"team": {"id": {"nin": list(team_ids)}}} if team_ids else {}
    return outside | _since(since)


def ids_filter(ids: Sequence[str]) -> dict[str, Any]:
    """The nodes of `ids`, whatever their scope."""
    return {"id": {"in": list(ids)}}


def set_filter(data_set: str, team_ids: Sequence[str] | None, since: str = "") -> dict[str, Any]:
    """A data set's nodes reached through `team_ids` (every team for None) and changed
    after `since`: projects a team can reach, their updates and documents, and customer
    requests on the teams' issues or on such projects."""
    accessible: dict[str, Any] | None = (
        None if team_ids is None else {"some": {"id": {"in": list(team_ids)}}}
    )
    scope: dict[str, Any]
    if data_set == "projects":
        scope = {"accessibleTeams": accessible} if accessible else {}
    elif data_set in ("project_updates", "documents"):
        scope = {"project": {"accessibleTeams": accessible}} if accessible else {}
    elif accessible:
        scope = {
            "or": [
                _scope(team_ids, ("issue", "team")),
                {"project": {"accessibleTeams": accessible}},
            ]
        }
    else:
        scope = {}
    return scope | _since(since)


def team_ids(src: KnowledgeSource) -> list[str] | None:
    """The ids of a tracker source's team items, in order; None for a workspace source,
    which reads every team the credential sees."""
    if any(i.get("type") == "workspace" for i in src.items):
        return None
    return [str(i["id"]) for i in src.items if i.get("type") == "team" and i.get("id")]


def issue_teams(src: KnowledgeSource) -> list[str] | None:
    """The team items whose data sets hold issues, by id; None when the workspace item
    reads them, [] when no item does."""
    if (found := next((i for i in src.items if i.get("type") == "workspace"), None)) is not None:
        return None if "issues" in item_data_sets(found) else []
    return [
        str(i["id"])
        for i in src.items
        if i.get("type") == "team" and i.get("id") and "issues" in item_data_sets(i)
    ]


def comment_counts_differ(stored: Mapping[str, int], listed: Mapping[str, int]) -> list[str]:
    """The ids of the stored issues, sorted, whose comment count (`stored`, as their copies
    record it) differs from a whole listing's (`listed`): an issue the listing lacks has
    none left, so one stored with comments differs."""
    return sorted(i for i, n in stored.items() if listed.get(i, 0) != n)


def access_for(team_private: bool, members: Sequence[str] | None) -> AccessList:
    """The access list a mirrored copy of a team's issue is written with: `anyone` for a
    public team, never an empty list, which would read as unread and hide it; a private
    team's members, or unread, which admits nobody, when they could not be read or there
    are none (an empty list is stored as unread)."""
    if not team_private:
        return AccessList(anyone=True)
    return AccessList(emails=tuple(members)) if members else UNREAD


# The statement a person attests for `private_teams` access `namespace`; the stored
# attestation holds its SHA-256, so a later change of the words is told apart.
PRIVATE_TEAMS_ATTESTATION: Final = (
    "Every reader of this namespace may read the issues of the tracker's private teams this "
    "source reads."
)
# Why an update never changes the attestation, and how to withdraw it: no turn would take
# the namespace-wide copies back, while removing the source retires them.
WITHDRAW_HINT: Final = (
    "private_teams_attested: set when the source is added; to withdraw it, remove the source "
    "(its copies retire), then add a new source with private_teams: members to keep the "
    "private teams for their members"
)


def parse_archived(value: Any) -> str:
    """`keep` or `retire` as sent; ValueError for any other value."""
    if value not in ("keep", "retire"):
        raise ValueError
    return str(value)


# Whether an archived issue is kept, marked archived (`keep`), or retired (`retire`).
# Only a source of team or workspace items takes it and the two below (`for_items`): a
# source of project items reads no issues.
ARCHIVED = OptionSpec(
    key="archived",
    default="keep",
    parse=parse_archived,
    expects="keep or retire",
    gate=LINEAR_LIFECYCLE_MIGRATION,
    for_items=names_teams,
)
# Who reads the copies of the private teams' issues the source reads; absent leaves them
# out. Set when the source is added.
PRIVATE_TEAMS = OptionSpec(
    key="private_teams",
    default=None,
    parse=parse_private_access,
    expects='{"access": "members"} or {"access": "namespace"}',
    gate=LINEAR_LIFECYCLE_MIGRATION,
    for_items=names_teams,
)
# A person's statement that every reader of the namespace may read the private teams'
# issues, which `private_teams` access `namespace` needs. Set when the source is added.
PRIVATE_TEAMS_ATTESTED = OptionSpec(
    key="private_teams_attested",
    default=None,
    parse=attestation_parser(PRIVATE_TEAMS_ATTESTATION),
    expects="true",
    person_only=True,
    gate=LINEAR_LIFECYCLE_MIGRATION,
    answer=answer_attested,
    for_items=names_teams,
)


# The fields of each issue's history its document shows as History turns; only a source
# of team or workspace items reads issues.
ISSUE_EVENT_FIELDS = event_fields_option("linear", for_items=names_teams)


def private_reads(src: KnowledgeSource) -> Literal["members", "namespace", ""]:
    """Who reads the copies of the private teams' issues `src` reads: `members`, each
    team's, on a source kept in the namespace's mirror; `namespace`, every reader of the
    namespace, once a person attested it; '' when private teams stay withheld."""
    access = private_access("linear", src.kind_options)
    if access == "members" and src.access == MIRRORED_ACCESS:
        return "members"
    attested = answer_attested(src.kind_options.get(PRIVATE_TEAMS_ATTESTED.key)) is True
    return "namespace" if access == "namespace" and attested else ""


def retires_archived(src: KnowledgeSource) -> bool:
    """Whether the source retires an archived issue rather than keeping it marked."""
    return str(src.kind_options.get(ARCHIVED.key, ARCHIVED.default)) == "retire"


def reads_team(src: KnowledgeSource, team: Any) -> bool:
    """Whether a turn of `src` reads the issues of `team` (an issue's team: its id and
    visibility): one its team items name for issues, or any on a workspace item that reads
    them, and a private one only on a source that reads private teams (`private_reads`).
    An issue that names no team is in none of them."""
    if not isinstance(team, Mapping):
        return False
    named = issue_teams(src)
    if named is not None and str(team.get("id") or "") not in named:
        return False
    return not team_private(team.get("visibility")) or bool(private_reads(src))


def team_data_sets(src: KnowledgeSource, team_id: str) -> tuple[str, ...]:
    """The data sets a tracker source's items name for a team: the workspace item's, which
    covers every team, else those of the team's own item; none for a team no item names."""
    workspace = next((i for i in src.items if i.get("type") == "workspace"), None)
    if workspace is not None:
        return item_data_sets(workspace)
    return next(
        (
            item_data_sets(i)
            for i in src.items
            if i.get("type") == "team" and i.get("id") and str(i["id"]) == team_id
        ),
        (),
    )


def reads_set_team(src: KnowledgeSource, data_set: str, team_id: str, *, private: bool) -> bool:
    """Whether a turn of `src` reads `data_set`, a data set other than issues, through a
    team it sees (`team_id`, `private` its visibility): one whose items name the set
    (`team_data_sets`); a private one only on a source that reads private teams
    (`private_reads`) and is not in the mirror, where the set's copies would admit
    anyone."""
    if data_set not in team_data_sets(src, team_id):
        return False
    return not private or (bool(private_reads(src)) and src.access != MIRRORED_ACCESS)


def reads_project(src: KnowledgeSource, project: Any) -> bool | None:
    """Whether a turn of `src` reads the documents of `project`, a document's project as
    `linear.document_reach` reads it (its id and the first page of its teams): one of its
    project items; on a source of team or workspace items, one that a team the source
    reads documents through reaches (`reads_set_team`), as the documents stream's filter
    scopes them (`set_filter`). None when none of the teams read does and more follow, or
    the answer names no teams: no evidence either way."""
    if not isinstance(project, Mapping):
        return False
    if not names_teams(src.items):
        return str(project.get("id") or "") in item_ids(src.items, "project")
    teams = project.get("teams")
    if not isinstance(teams, Mapping) or not isinstance(teams.get("nodes"), list):
        return None
    if any(
        isinstance(team, Mapping)
        and team.get("id")
        and reads_set_team(
            src, "documents", str(team["id"]), private=team_private(team.get("visibility"))
        )
        for team in teams["nodes"]
    ):
        return True
    info = teams.get("pageInfo")
    whole = isinstance(info, Mapping) and info.get("hasNextPage") is False
    return False if whole else None


def authors_keyed(items: Sequence[Mapping[str, Any]]) -> Keyed:
    """How many of a tracker source's items key their authors by user id: a team or
    workspace item's issues and their comments do; a project item, and every other data
    set, names them by display name alone."""
    sets = [
        s
        for i in items
        for s in (("project",) if i.get("type") == "project" else item_data_sets(i))
    ]
    keyed = sum(s == "issues" for s in sets)
    return "none" if not keyed else "all" if keyed == len(sets) else "some"


def _user_id(value: str) -> str:
    """A user's id lower-cased, as the API answers it; '' for a value that is no UUID."""
    lowered = value.lower()
    return lowered if TRACKER_ID_RE.fullmatch(lowered) else ""


SPEC = KindSpec(
    kind="linear",
    item_types=tuple(ITEM_FIELDS["linear"]),
    document_item_types=frozenset({ISSUE_TYPE, ""}),
    options=(AUTHOR_TAGS, ARCHIVED, PRIVATE_TEAMS, PRIVATE_TEAMS_ATTESTED, ISSUE_EVENT_FIELDS),
    author_tags_default=frozenset({ISSUE_TYPE}),
    ceiling=Terms("allowed"),
    capabilities=capabilities(
        listing="Y",
        list_changes="Y",
        removal_evidence="Y",
        complete_enumeration="Y",
        document_permissions="Y",
        identities="P",
        service_auth="Y",
        live_ops="Y",
        revisions="Y",
        subscriptions="Y",
    ),
    lag=KindLag(
        freshness_target_s=FRESHNESS_TARGET_S["linear"],
        deletion_s=26 * 3600,
        permissions_s=60 * 60,
    ),
    facet_prefixes=FACET_PREFIXES,
    kind_tag_prefixes=(TEAM_TAG, PROJECT_TAG, STATE_TAG, LABEL_TAG, PRIORITY_TAG),
    document_id=document_id,
    synced_at=synced_at,
    # An issue's turns are keyed `uid:linear:<user id>`; a project item's documents name
    # their authors by display name alone (`authors_keyed`).
    author_id_form="linear:<user id>",
    author_id_of=_user_id,
    authors_keyed=authors_keyed,
)

__all__ = [
    "ADDRESS_KIND",
    "ARCHIVED",
    "ISSUE_EVENT_FIELDS",
    "ISSUE_TYPE",
    "MOVES_STATE",
    "ORG_STATE",
    "OTHER_SETS",
    "PRIVATE_TEAMS",
    "PRIVATE_TEAMS_ATTESTATION",
    "PRIVATE_TEAMS_ATTESTED",
    "REMOVALS_STATE",
    "SETS_STATE",
    "SET_DOCUMENTS",
    "SPEC",
    "STREAMS_STATE",
    "TEAMS_STATE",
    "TEAM_ARCHIVED",
    "TEAM_NOT_VISIBLE",
    "TEAM_OK",
    "TEAM_PRIVATE",
    "WITHDRAW_HINT",
    "LinearAddress",
    "access_for",
    "address",
    "authors_keyed",
    "comment_counts_differ",
    "comment_filter",
    "customer_request_document",
    "digest_of",
    "document_id",
    "field_changes",
    "history_digest",
    "history_of",
    "ids_filter",
    "issue_comment_filter",
    "issue_document",
    "issue_filter",
    "issue_record",
    "issue_revision",
    "issue_tags",
    "issue_teams",
    "later",
    "non_human",
    "outside_filter",
    "parse_address",
    "parse_archived",
    "private_reads",
    "project_doc",
    "project_document",
    "project_document_file",
    "project_update_document",
    "reads_project",
    "reads_set_team",
    "reads_team",
    "retires_archived",
    "revision_of",
    "revision_time",
    "set_filter",
    "synced_at",
    "team_data_sets",
    "team_held",
    "team_ids",
    "team_private",
]
