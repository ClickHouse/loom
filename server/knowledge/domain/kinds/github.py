"""The `github` kind: the issues of a source's repositories, and the pull requests of those
whose item sets `pulls`, each one document whose turns are its body and its comments.
Pure: no I/O. The client is `server.clients.github_issues`, the turn
`server.knowledge.app.source_sync_github` and the pull requests' composition
`server.knowledge.domain.kinds.github_pulls`.

An issue lives at `github://<owner>/<repo>/issues/<number>` and a pull request at
`github://<owner>/<repo>/pull/<number>`, either's item id `<owner>/<repo>#<number>` (the
two share one sequence of numbers), the repository's name lower-cased in each. Its
revision is its `updated_at`, joined by the digest of its repository item's ignore lists
once one is set, and an issue's also by that of the source's history fields once they are
not the default, so a change of the lists composes every item again and one of the fields
every issue. An issue's History turns are its timeline's status, resolution and assignee
changes, or the fields `issue_event_fields` names (`field_changes`). Each document stores
GitHub's node id of its item (`source_fields.DOCUMENT_ID_KEY`), which a transfer to
another repository keeps. A source reads through a GitHub App installation that holds read
access to issues and metadata, and to pull requests for `pulls`, and nothing more; a
private repository is read only once a person attests that the namespace's readers are its
intended audience (`private_repositories_attested`).

The facts GitHub states of an item become links through the kind's default profile
(`DEFAULT_PROFILE`): a pull request stores the issues it closes and its commits
(`github_pulls.change_facts`), an issue the pull requests that close it and the item it is
a duplicate of (`issue_facts`). A derive of a pull request also aliases each of its
commits' addresses to it and links it to the original a backport rule names
(`derive_extra`), once every live replica runs `GITHUB_LINKS_MIGRATION`.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal
from urllib.parse import urlsplit

from server.core.datetimes import parse_iso_aware, utc_now
from server.core.errors import ValidationError
from server.core.github_values import FeedInputError, positive_id, repository
from server.knowledge.domain import reference_rules
from server.knowledge.domain.item_links import (
    AliasAssertion,
    AliasReason,
    Basis,
    Contribution,
    DeriveInput,
    LinkAssertion,
    field_asserter,
)
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    NativeDocument,
    NumberedItems,
    OptionSpec,
    answer_attested,
    capabilities,
)
from server.knowledge.domain.kinds.issues import (
    NO_HISTORY,
    ComposedIssue,
    IgnoreLists,
    IssueComment,
    IssueEvent,
    IssueHistory,
    IssueRecord,
    default_event_fields,
    event_fields_option,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.source_fields import DOCUMENT_ID_KEY
from server.knowledge.domain.source_profile import BackportRule, SourceProfile
from server.knowledge.domain.sources import (
    GITHUB_BOARDS_MIGRATION,
    GITHUB_SOURCE_MIGRATION,
    IGNORE_LISTS,
    ITEM_FIELDS,
    KnowledgeSource,
)
from server.knowledge.domain.trust_policy import decide, origin_of
from server.settings import settings

# The first build that derives a github item's structured links and keeps backport rules:
# a derive applies the kind's default link rules and `derive_extra`, and a profile stores
# `backports`, only once every live replica runs it.
GITHUB_LINKS_MIGRATION: Final = 388

ADDRESS_ROOT = "github://"
PULL_SEGMENT = "pull"  # a pull request's address segment, where an issue's is `issues`
ITEM_TYPE = "issue_thread"
# The installation permission whose read a repository item's `pulls` needs.
PULLS_PERMISSION = "pull_requests"
# The installation permission whose read a repository item's `boards` and the kind's
# `board_rules` need: the owners' boards (`kinds.github_boards`).
BOARDS_PERMISSION = "organization_projects"
MAX_DOCUMENT_ID_CHARS = 128  # not a setting: a node id is far shorter
REPOSITORY_TAG, STATE_TAG, LABEL_TAG = "repository:", "state:", "label:"
MAX_LABELS = 100  # not a setting: the API's own ceiling on an issue's labels
MAX_KEY_CHARS = 16 * 1024  # not a setting: a PEM private key, with room to spare
# How a participant's store id names GitHub's numeric user id, `id:<n>`: a form no login
# takes (a login holds no `:`), so the upstream id `github:id:<n>` is never a login's
# `github:<login>`, as the code plane's change history keys the same kind.
USER_ID_PREFIX = "id:"
# What the REST API ends a bot account's login with (`dependabot[bot]`) and GraphQL
# leaves off (`dependabot`); a person's login never holds `[`.
BOT_SUFFIX: Final = "[bot]"
# The user's number after it, written plainly as the API answers it.
_USER_NUMBER_RE = re.compile(r"[1-9][0-9]*")
# Both forms the App's settings page shows, its numeric id and its client id, sign its
# assertion.
_APP_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_ADDRESS_RE = re.compile(r"github://([^/#]+)/([^/#]+)/(issues|pull)/([1-9][0-9]*)")
# The hosts an issue's or a pull request's web link lives on, and its path there, any
# page of the item included (`/pull/<n>/files`).
LINK_HOSTS: Final = frozenset({"github.com", "www.github.com"})
_LINK_PATH_RE = re.compile(r"/([^/]+)/([^/]+)/(issues|pull)/([1-9][0-9]*)(?:/.*)?")
COMMIT_SEGMENT = "commit"  # a commit's address segment
SHA_RE: Final = re.compile(r"[0-9a-f]{40}")  # a full commit hash, as an alias stores it
# The metadata keys of the facts the kind's default link rules read, each a list of
# addresses or commit hashes; the count of a pull request's commits left out.
CLOSES_KEY: Final = "source_closes"
CLOSED_BY_KEY: Final = "source_closed_by"
DUPLICATE_OF_KEY: Final = "source_duplicate_of"
COMMITS_KEY: Final = "source_commits"
COMMITS_OMITTED_KEY: Final = "source_commits_omitted"
HEAD_REF_KEY: Final = "source_head_ref"
DUPLICATE_TARGETS_MAX = 5  # not a setting: an issue duplicates one item, rarely a few
# The timeline events that mark an issue a duplicate of another item and take it back.
MARKED_DUPLICATE, UNMARKED_DUPLICATE = "MarkedAsDuplicateEvent", "UnmarkedAsDuplicateEvent"
# The GraphQL state of a pull request closed unmerged; a merged one's is `MERGED`.
CLOSED_UNMERGED: Final = "CLOSED"
# The trust rule a backport link's origin names, and the asserter the sync's diff owns.
BACKPORTS_RULE: Final = "backports"
BACKPORT_ASSERTER: Final = field_asserter(BACKPORTS_RULE)
BACKPORT_NUMBER_DIGITS = 10  # not a setting: a pull request number has fewer
_TITLE_NUMBER = re.compile(r"^#[0-9]+ ")  # the `#<n> ` a document's title starts with
# The refusal of a credential in any other form; it never echoes a value.
CREDENTIAL_FORM = (
    "credential: a GitHub App's app_id (its id or client id), installation_id and "
    "private_key as JSON"
)
Ignored = Literal["", "label", "issue_author"]


@dataclass(frozen=True, slots=True)
class AppCredential:
    app_id: str
    installation_id: int
    private_key: str = field(repr=False)  # PEM


def parse_credential(text: str) -> AppCredential:
    """A source's stored credential: JSON `{"app_id", "installation_id", "private_key"}`.
    ValueError with CREDENTIAL_FORM for any other text."""
    try:
        raw = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError(CREDENTIAL_FORM) from None
    if not isinstance(raw, dict) or set(raw) != {"app_id", "installation_id", "private_key"}:
        raise ValueError(CREDENTIAL_FORM)
    app_id, key = raw["app_id"], raw["private_key"]
    if isinstance(app_id, int) and not isinstance(app_id, bool) and app_id > 0:
        app_id = str(app_id)
    try:
        installation = positive_id(raw["installation_id"])
    except FeedInputError:
        raise ValueError(CREDENTIAL_FORM) from None
    if not isinstance(app_id, str) or not _APP_ID_RE.fullmatch(app_id):
        raise ValueError(CREDENTIAL_FORM)
    if not isinstance(key, str) or not key.strip() or len(key) > MAX_KEY_CHARS:
        raise ValueError(CREDENTIAL_FORM)
    return AppCredential(app_id, installation, key)


def address(full_name: str, number: int) -> str:
    """`github://<owner>/<repo>/issues/<number>`."""
    return f"{ADDRESS_ROOT}{full_name}/issues/{number}"


def pull_address(full_name: str, number: int) -> str:
    """`github://<owner>/<repo>/pull/<number>`."""
    return f"{ADDRESS_ROOT}{full_name}/{PULL_SEGMENT}/{number}"


def link_addresses(link: str) -> tuple[str, ...]:
    """The addresses an issue's or a pull request's web link may name the item by: the
    form its segment names, then the other, since an issue and a pull request share one
    sequence of numbers and the host serves either at both links. The repository is
    lower-cased, as the sync stores it. () for any other link."""
    try:
        url = urlsplit(link.strip())
    except ValueError:
        return ()
    found = _LINK_PATH_RE.fullmatch(url.path)
    if url.scheme not in ("https", "http") or url.hostname not in LINK_HOSTS or not found:
        return ()
    try:
        full_name = repository(f"{found[1]}/{found[2]}").lower()
    except FeedInputError:
        return ()
    number = int(found[4])
    forms = (address(full_name, number), pull_address(full_name, number))
    return forms[::-1] if found[3] == PULL_SEGMENT else forms


def commit_address(full_name: str, sha: str) -> str:
    """`github://<owner>/<repo>/commit/<sha>`, the hash lower-cased."""
    return f"{ADDRESS_ROOT}{full_name}/{COMMIT_SEGMENT}/{sha.lower()}"


def is_pull(source_uri: str) -> bool:
    """Whether `source_uri` is a pull request's address, by its segment: an owner or a
    repository named `pull` holds issues too."""
    found = _ADDRESS_RE.fullmatch(source_uri)
    return found is not None and found[3] == PULL_SEGMENT


def file_id(full_name: str, number: int) -> str:
    """The item id an issue or a pull request is listed and stored under:
    `<owner>/<repo>#<number>`."""
    return f"{full_name}#{number}"


def takes_pulls(item: Mapping[str, Any]) -> bool:
    """Whether a repository item's pull requests are written too (`pulls`)."""
    return item.get("pulls") is True


def pulls_readable(permissions: Mapping[str, str]) -> bool:
    """Whether an installation's permissions read pull requests."""
    return permissions.get(PULLS_PERMISSION) == "read"


def boards_readable(permissions: Mapping[str, str]) -> bool:
    """Whether an installation's permissions read the owners' boards."""
    return permissions.get(BOARDS_PERMISSION) == "read"


def node_metadata(node_id: Any) -> dict[str, str]:
    """The metadata a document stores of its item's node id, cut to
    MAX_DOCUMENT_ID_CHARS; none for an item without one."""
    if not isinstance(node_id, str) or not node_id:
        return {}
    return {DOCUMENT_ID_KEY: node_id[:MAX_DOCUMENT_ID_CHARS]}


def document_id(source_uri: str, metadata: Mapping[str, Any]) -> Mapping[str, str] | None:
    """`{owner, repo, number}` of an issue's or a pull request's address; None for any
    other address."""
    found = _ADDRESS_RE.fullmatch(source_uri)
    if found is None:
        return None
    return {"owner": found[1], "repo": found[2], "number": found[4]}


def synced_at(detail: Mapping[str, Any], source_uri: str) -> datetime | None:
    """When the item's repository last started an incremental listing that reached its
    last page with no error: every change before it is in its copy. An issue reads
    `listed_at`; a pull request `pulls_listed_at`, the start of the last such listing
    that read the repository's pull requests with no backfill under way, since a listing
    that passes over them keeps their copies as they were. None without that time."""
    found = _ADDRESS_RE.fullmatch(source_uri)
    repositories = detail.get("github_repositories")
    if found is None or not isinstance(repositories, Mapping):
        return None
    entry = repositories.get(f"{found[1]}/{found[2]}")
    key = "pulls_listed_at" if found[3] == PULL_SEGMENT else "listed_at"
    return parse_iso_aware(entry.get(key)) if isinstance(entry, Mapping) else None


def repositories_of(src: KnowledgeSource) -> dict[str, Mapping[str, Any]]:
    """Each `repository` item of the source by its id, `owner/name` lower-cased, in the
    source's order."""
    return {
        str(item["id"]): item
        for item in src.items
        if item.get("type") == "repository" and item.get("id")
    }


def repo_id_of(state: Mapping[str, Any]) -> int | None:
    """GitHub's id of a repository as its own entry of the sync state records it; None
    when the entry holds no positive id, so no answer is compared with a guess."""
    value = state.get("repo_id")
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int(value)
    return value if type(value) is int and value > 0 else None


def repo_id_in(detail: Mapping[str, Any], key: str) -> int | None:
    """GitHub's id of the repository `key` (`owner/name`) as its source's sync state records
    it (`repo_id_of`); None without its entry."""
    repositories = detail.get("github_repositories")
    entry = repositories.get(key) if isinstance(repositories, Mapping) else None
    return repo_id_of(entry) if isinstance(entry, Mapping) else None


def revision_digest(item: Mapping[str, Any], fields: Sequence[str]) -> str:
    """The first 8 hex of the SHA-256 of the repository item's three ignore lists, each
    sorted, and of the source's history `fields` when they are not the kind's default;
    '' while every list is empty and the fields are the default."""
    lists: list[list[str]] = [sorted(item.get(k) or ()) for k in IGNORE_LISTS]
    if tuple(fields) != default_event_fields("github"):
        lists.append(list(fields))
    elif not any(lists):
        return ""
    return hashlib.sha256(json.dumps(lists).encode()).hexdigest()[:8]


def pull_digest(item: Mapping[str, Any]) -> str:
    """The digest a pull request's revision carries: that of the repository item's ignore
    lists alone (`revision_digest` under the default fields), since a pull request's
    document holds no History, so a change of the source's history fields writes none of
    them again."""
    return revision_digest(item, default_event_fields("github"))


def revision(updated_at: str, digest: str) -> str:
    """An issue's or pull request's revision: its `updated_at`, then `#<digest>` once its
    digest is set (`revision_digest`, `pull_digest`)."""
    return f"{updated_at}#{digest}" if digest else updated_at


def non_human(user: Mapping[str, Any] | None) -> bool:
    """A bot or App account: typed `Bot`, or a login ending `[bot]`."""
    if not isinstance(user, Mapping):
        return False
    kind = str(user.get("type") or user.get("__typename") or "")
    return kind == "Bot" or str(user.get("login") or "").endswith(BOT_SUFFIX)


def login_of(user: Any) -> str:
    """A user's login; '' without one."""
    return str(user.get("login") or "") if isinstance(user, Mapping) else ""


def listed_login(ignore: Collection[str], login: str, bot: bool) -> bool:
    """Whether an ignore list (lower-cased) names the account `login` in any case: a bot
    by its login with or without BOT_SUFFIX, since REST and GraphQL spell it apart, and
    a person by its login alone, so `name[bot]` never names the person `name`."""
    name = login.lower()
    if not bot:
        return name in ignore
    name = name.removesuffix(BOT_SUFFIX)
    return name in ignore or name + BOT_SUFFIX in ignore


def _labels(entry: Mapping[str, Any]) -> tuple[str, ...]:
    names = (str(lb.get("name") or "") for lb in entry.get("labels") or () if isinstance(lb, dict))
    return tuple(n for n in names if n)[:MAX_LABELS]


def ignored_label(entry: Mapping[str, Any], item: Mapping[str, Any]) -> str:
    """The first of a listed issue's labels the repository item's ignore list names, as the
    list holds it (lower-cased); '' when it names none."""
    ignore = set(item.get("ignore_labels") or ())
    return next((n for n in (lb.lower() for lb in _labels(entry)) if n in ignore), "")


def ignored(entry: Mapping[str, Any], item: Mapping[str, Any]) -> Ignored:
    """Why the repository item's ignore lists keep a listed issue out: `label` for one of
    its labels, `issue_author` for its author (`listed_login`); '' when neither does."""
    if ignored_label(entry, item):
        return "label"
    user = entry.get("user")
    authors = set(item.get("ignore_issue_authors") or ())
    if listed_login(authors, login_of(user), non_human(user)):
        return "issue_author"
    return ""


def user_id_of(user: Any, key: str) -> str:
    """The user's numeric id under `key` as a store id (`USER_ID_PREFIX`); '' without one."""
    value = user.get(key) if isinstance(user, Mapping) else None
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{USER_ID_PREFIX}{value}"
    return ""


def _at(text: Any) -> datetime:
    """An upstream time; the issue's own times are always set, so a missing one reads as
    now rather than the epoch."""
    return parse_iso_aware(text) or utc_now()


def record_of(
    entry: Mapping[str, Any],
    comments: Sequence[Mapping[str, Any]],
    full_name: str,
    history: IssueHistory = NO_HISTORY,
) -> IssueRecord:
    """The issue as the composer reads it, with its field changes (`history_of`): each
    author named by login and keyed by the numeric user id (the issue's REST `user.id`, a
    comment author's or an actor's `databaseId`) as `id:<n>`."""
    user = entry.get("user")
    state = str(entry.get("state") or "")
    reason = str(entry.get("state_reason") or "")
    return IssueRecord(
        number=f"#{entry['number']}",
        title=str(entry.get("title") or ""),
        url=str(entry.get("html_url") or ""),
        container_label="Repository",
        container=full_name,
        state=f"{state} ({reason})" if state == "closed" and reason else state,
        labels=_labels(entry),
        author=login_of(user),
        author_id=user_id_of(user, "id"),
        author_non_human=non_human(user),
        opened_at=_at(entry.get("created_at")),
        body=str(entry.get("body") or ""),
        comments=tuple(comment_of(c) for c in comments),
        events=history.events,
        events_total=history.total,
        events_more=history.more,
    )


def comment_of(node: Mapping[str, Any]) -> IssueComment:
    """A GraphQL comment node as the composer reads it."""
    author = node.get("author")
    return IssueComment(
        author=login_of(author),
        author_id=user_id_of(author, "databaseId"),
        non_human=non_human(author),
        created_at=_at(node.get("createdAt")),
        url=str(node.get("url") or ""),
        body=str(node.get("body") or ""),
        hidden=bool(node.get("isMinimized")),
    )


# The timeline item types of each field of `issue_event_fields`: a turn asks the
# timeline for the union over the source's fields only, so each item it counts is one
# event (`field_changes`).
TIMELINE_TYPES: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "status": ("CLOSED_EVENT", "REOPENED_EVENT"),
        "resolution": ("CLOSED_EVENT",),
        "assignee": ("ASSIGNED_EVENT", "UNASSIGNED_EVENT"),
        "labels": ("LABELED_EVENT", "UNLABELED_EVENT"),
        "title": ("RENAMED_TITLE_EVENT",),
        "milestone": ("MILESTONED_EVENT", "DEMILESTONED_EVENT"),
    }
)


def timeline_types(fields: Sequence[str]) -> tuple[str, ...]:
    """The timeline item types the history of `fields` reads, sorted."""
    return tuple(sorted({t for f in fields for t in TIMELINE_TYPES.get(f, ())}))


def _reason(item: Mapping[str, Any]) -> str:
    """A closed event's `stateReason` as an issue's state shows it: `not planned`."""
    return str(item.get("stateReason") or "").lower().replace("_", " ")


# The timeline items that set or unset a field's value: (field, whether the item unsets it).
_PAIRED: Final[Mapping[str, tuple[str, bool]]] = MappingProxyType(
    {
        "AssignedEvent": ("assignee", False),
        "UnassignedEvent": ("assignee", True),
        "LabeledEvent": ("labels", False),
        "UnlabeledEvent": ("labels", True),
        "MilestonedEvent": ("milestone", False),
        "DemilestonedEvent": ("milestone", True),
    }
)


def _value_of(item: Mapping[str, Any], field_name: str) -> str:
    """The value a paired timeline item sets or unsets: a login, a label or a milestone."""
    if field_name == "assignee":
        return login_of(item.get("assignee"))
    if field_name == "labels":
        label = item.get("label")
        return str(label.get("name") or "") if isinstance(label, Mapping) else ""
    return str(item.get("milestoneTitle") or "")


def _change(item: Mapping[str, Any], fields: Collection[str]) -> tuple[str, str, str] | None:
    """(field, from, to) of one timeline item, of a field among `fields`; None for an item
    of another type or field. A closed event is one `status` change, its reason shown
    when `resolution` is among the fields too, or else one `resolution` change, to
    `closed` for a closing that names no reason."""
    kind = str(item.get("__typename") or "")
    if kind == "ClosedEvent":
        reason = _reason(item)
        if "status" in fields:
            return (
                "status",
                "open",
                f"closed ({reason})" if reason and "resolution" in fields else "closed",
            )
        return ("resolution", "", reason or "closed") if "resolution" in fields else None
    if kind == "ReopenedEvent":
        return ("status", "closed", "open") if "status" in fields else None
    if kind == "RenamedTitleEvent":
        if "title" not in fields:
            return None
        return "title", str(item.get("previousTitle") or ""), str(item.get("currentTitle") or "")
    paired = _PAIRED.get(kind)
    if paired is None or paired[0] not in fields:
        return None
    field_name, unsets = paired
    value = _value_of(item, field_name)
    return (field_name, value, "") if unsets else (field_name, "", value)


def field_changes(
    nodes: Sequence[Mapping[str, Any]], fields: Collection[str], *, issue_url: str
) -> tuple[IssueEvent, ...]:
    """The issue's timeline items as field changes, one event an item, of `fields` alone:
    each by its actor's login keyed `id:<databaseId>`, linked to the item where it has a
    link (a closed event) and to the issue otherwise."""
    events: list[IssueEvent] = []
    for item in nodes:
        change = _change(item, fields)
        if change is None:
            continue
        actor = item.get("actor")
        events.append(
            IssueEvent(
                field=change[0],
                from_value=change[1],
                to_value=change[2],
                actor=login_of(actor),
                actor_id=user_id_of(actor, "databaseId"),
                actor_non_human=non_human(actor),
                at=_at(item.get("createdAt")),
                url=str(item.get("url") or "") or issue_url,
                event_id=str(item.get("id") or ""),
            )
        )
    return tuple(events)


def history_of(
    nodes: Sequence[Mapping[str, Any]], total: int, fields: Collection[str], *, issue_url: str
) -> IssueHistory:
    """The issue's history as its timeline read answered it: the first item and the
    latest, and `total`, the count of every item of the fields' types."""
    events = field_changes(nodes, fields, issue_url=issue_url)
    return IssueHistory(events, max(total, len(events)))


def ignore_lists(record: IssueRecord, item: Mapping[str, Any]) -> IgnoreLists:
    """The composer's ignore lists for a record: the item's ignored labels, issue authors
    and commenters, each in the record's own spellings (the item holds them lower-cased,
    and the composer matches whole and in case), a login matched as `listed_login` does.
    A commenter is held with whether it is a bot, since GraphQL gives the bot `name[bot]`
    the login `name`, the person `name`'s own: a list naming the bot keeps the person's
    comments. A listed issue's labels and author were checked before its comments were
    read (`ignored`); a pull request read again by itself is checked here, where the
    composer drops it."""
    labels, authors = (
        set(item.get("ignore_labels") or ()),
        set(item.get("ignore_issue_authors") or ()),
    )
    commenters = set(item.get("ignore_comment_authors") or ())
    author_listed = listed_login(authors, record.author, record.author_non_human)
    return IgnoreLists(
        labels=frozenset(lb for lb in record.labels if lb.lower() in labels),
        issue_authors=frozenset({record.author} if author_listed else ()),
        comment_authors=frozenset(
            (c.author, c.non_human)
            for c in record.comments
            if listed_login(commenters, c.author, c.non_human)
        ),
    )


def tags(entry: Mapping[str, Any], full_name: str) -> tuple[str, ...]:
    """The issue's own tags: its repository, its state and each of its labels."""
    state = str(entry.get("state") or "")
    return (
        f"{REPOSITORY_TAG}{full_name}",
        *((f"{STATE_TAG}{state}",) if state else ()),
        *(f"{LABEL_TAG}{name}" for name in _labels(entry)),
    )


def document(
    entry: Mapping[str, Any],
    composed: ComposedIssue,
    full_name: str,
    *,
    digest: str,
    unread_comments: int = 0,
    facts: Mapping[str, Any] | None = None,
) -> NativeDocument:
    """The issue's document: titled `#<n> <title>`, dated by its exact creation and change
    times, with its node id (`node_metadata`) and the `facts` read of it (`issue_facts`).
    `unread_comments` are the oldest ones the comment read left out, counted with those the
    composer cut for size."""
    n, title = int(entry["number"]), str(entry.get("title") or "")
    updated_at = str(entry.get("updated_at") or "")
    modified = parse_iso_aware(updated_at)
    user = entry.get("user")
    return NativeDocument(
        source_uri=address(full_name, n),
        item_id=file_id(full_name, n),
        title=f"#{n} {title}",
        text=composed.text,
        link=str(entry.get("html_url") or ""),
        tags=tags(entry, full_name),
        revision=revision(updated_at, digest),
        ingested_format="markdown",
        modified_at=modified,
        created_at=parse_iso_aware(entry.get("created_at")),
        author=login_of(user),
        author_kind="bot" if non_human(user) else "person",
        status="current",
        item_type=ITEM_TYPE,
        turn_map=composed.turn_map(topic=title, item_time=modified or utc_now()),
        access=None,
        counts={**composed.dropped, "cut_comments": composed.cut_comments + unread_comments},
        metadata=node_metadata(entry.get("node_id")) | dict(facts or {}),
    )


def nodes_of(connection: Any) -> tuple[Mapping[str, Any], ...]:
    """The object nodes of a GraphQL connection; none for a value of another shape."""
    nodes = connection.get("nodes") if isinstance(connection, Mapping) else None
    return tuple(n for n in nodes or () if isinstance(n, Mapping))


def ref_of(node: Any) -> tuple[str, int] | None:
    """(`owner/repo` lower-cased, number) of a GraphQL issue or pull request reference,
    `{number, repository {nameWithOwner}}`; None without both."""
    if not isinstance(node, Mapping):
        return None
    repo, number = node.get("repository"), node.get("number")
    name = repo.get("nameWithOwner") if isinstance(repo, Mapping) else None
    if not isinstance(name, str) or type(number) is not int or number < 1:
        return None
    try:
        return repository(name).lower(), number
    except FeedInputError:
        return None


def ref_address(node: Any) -> str | None:
    """The address of a GraphQL reference typed `Issue` or `PullRequest`; None for any
    other."""
    found = ref_of(node)
    kind = node.get("__typename") if isinstance(node, Mapping) else None
    if found is None or kind not in ("Issue", "PullRequest"):
        return None
    return (pull_address if kind == "PullRequest" else address)(*found)


def duplicate_targets(
    events: Iterable[Mapping[str, Any]], *, reason: str, full_name: str, number: int
) -> list[str]:
    """The addresses of the items the issue `full_name#number` is a duplicate of, while
    its state reason is `duplicate`: each item a mark of this issue named as the one kept,
    whose latest mark or unmark of this issue is a mark, oldest event first. None for any
    other state reason, and an event that marks another issue counts for nothing."""
    if reason != "duplicate":
        return []
    marked: dict[str, bool] = {}
    for e in sorted(events, key=lambda e: str(e.get("createdAt") or "")):
        kind = e.get("__typename")
        if kind not in (MARKED_DUPLICATE, UNMARKED_DUPLICATE):
            continue
        if ref_of(e.get("duplicate")) != (full_name, number):
            continue
        if (target := ref_address(e.get("canonical"))) is not None:
            marked[target] = kind == MARKED_DUPLICATE
    return sorted(t for t, on in marked.items() if on)[:DUPLICATE_TARGETS_MAX]


def issue_facts(
    entry: Mapping[str, Any], node: Mapping[str, Any], full_name: str
) -> dict[str, list[str]]:
    """What an issue's document stores of the facts its first comment page asked
    (`github_issues.issue_thread`): the items it is a duplicate of (`duplicate_targets`,
    under DUPLICATE_OF_KEY) and the pull requests that close it, each in its own
    repository, open or merged: one closed unmerged closes nothing (CLOSED_BY_KEY). A fact
    not asked, or with no value, is left out."""
    facts: dict[str, list[str]] = {}
    duplicates = duplicate_targets(
        nodes_of(node.get("timelineItems")),
        reason=str(entry.get("state_reason") or ""),
        full_name=full_name,
        number=int(entry["number"]),
    )
    if duplicates:
        facts[DUPLICATE_OF_KEY] = duplicates
    closing = nodes_of(node.get("closedByPullRequestsReferences"))
    refs = (ref_of(n) for n in closing if n.get("state") != CLOSED_UNMERGED)
    if closed_by := sorted({pull_address(*r) for r in refs if r}):
        facts[CLOSED_BY_KEY] = closed_by
    return facts


def attested_sha256(private: Iterable[tuple[int, str]]) -> str:
    """The SHA-256 an attestation records over the private repositories it covers, each
    `<id>\\t<owner>/<name>\\n`, sorted, so the set it was given for is told apart."""
    lines = sorted(f"{repo_id}\t{full_name}\n" for repo_id, full_name in private)
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def parse_attested(value: Any) -> dict[str, str]:
    """The attestation as stored once given: when; the handler adds what it covers
    (`attestation`). ValueError for any value but true."""
    if value is not True:
        raise ValueError
    return {"at": utc_now().isoformat()}


def attestation(given: Mapping[str, Any], private: Iterable[tuple[int, str]]) -> dict[str, Any]:
    """The attestation `given` (when) as the source stores it once its probe listed the
    `private` repositories (GitHub's id, `owner/name`): with their SHA-256, which the
    audit row holds too, and their ids, which a turn reads."""
    covered = list(private)
    ids = sorted({repo_id for repo_id, _ in covered})
    return {**given, "sha256": attested_sha256(covered), "repository_ids": ids}


def attested(kind_options: Mapping[str, Any]) -> bool:
    """Whether a person's attestation of the source's private repositories is stored."""
    return answer_attested(kind_options.get("private_repositories_attested")) is True


def attested_ids(kind_options: Mapping[str, Any]) -> frozenset[int]:
    """GitHub's ids of the private repositories the stored attestation covers: the ones it
    was given for, never one that turned private, or was made again, since."""
    if not attested(kind_options):
        return frozenset()
    ids = kind_options["private_repositories_attested"].get("repository_ids")
    return frozenset(i for i in ids if type(i) is int) if isinstance(ids, list) else frozenset()


# The reason a turn leaves a private repository no person attested `no_access` for, which a
# fresh read takes as not public whatever the entry's `private` says (`readable_id`).
PRIVATE_UNATTESTED: Final = "private_unattested"


def readable_id(detail: Mapping[str, Any], key: str, kind_options: Mapping[str, Any]) -> int | None:
    """GitHub's id of the repository `key` (`repo_id_in`) when its issues are read as a turn
    reads them: its last turn found it public, or the stored attestation covers its id
    (`attested_ids`). None otherwise, for an entry that records no privacy too: a
    repository made private, or made again as private, after a person's statement is
    never read. An entry left PRIVATE_UNATTESTED is not public whatever its `private`
    says, since a turn that records no privacy keeps the one an earlier turn wrote."""
    repo_id = repo_id_in(detail, key)
    if repo_id is None:
        return None
    entry = detail["github_repositories"][key]
    public = entry.get("private") is False and entry.get("status_reason") != PRIVATE_UNATTESTED
    return repo_id if public or repo_id in attested_ids(kind_options) else None


# A person's statement that the namespace's readers are the intended audience of the
# source's private repositories, without which a private repository is not read.
PRIVATE_REPOSITORIES_ATTESTED = OptionSpec(
    key="private_repositories_attested",
    default=None,
    parse=parse_attested,
    expects="true, given by a person",
    person_only=True,
    gate=GITHUB_SOURCE_MIGRATION,
    answer=answer_attested,
)


BOARD_RULES_MAX: Final = 20  # not a setting: the add and update ops' wire contract
BOARD_RULE_CHARS: Final = 100  # not a setting: as BOARD_RULES_MAX
BOARD_RULES_FORM: Final = (
    f"a list of at most {BOARD_RULES_MAX} name patterns of 1 to {BOARD_RULE_CHARS} characters"
)


def parse_board_rules(raw: Any) -> tuple[str, ...]:
    """The option `board_rules` as stored: at most BOARD_RULES_MAX patterns of 1 to
    BOARD_RULE_CHARS printable characters, each once, in the order sent; [] clears them.
    ValueError for any other value."""
    if not isinstance(raw, list) or len(raw) > BOARD_RULES_MAX:
        raise ValueError(BOARD_RULES_FORM)
    for rule in raw:
        if not isinstance(rule, str) or not 0 < len(rule) <= BOARD_RULE_CHARS:
            raise ValueError(BOARD_RULES_FORM)
        if not rule.isprintable():
            raise ValueError(BOARD_RULES_FORM)
    return tuple(dict.fromkeys(raw))


def answer_board_rules(stored: Any) -> list[str] | None:
    """The stored rules as a source's entry answers them; None while none is set."""
    return list(stored) if stored else None


# Name patterns over the titles of the repositories' owners' open boards: a board whose
# title one matches is proposed for approval, and read only once an admin adds its number
# to a repository item's `boards` (`github_boards.matching_rule`).
BOARD_RULES = OptionSpec(
    key="board_rules",
    default=(),
    parse=parse_board_rules,
    expects=BOARD_RULES_FORM,
    gate=GITHUB_BOARDS_MIGRATION,
    answer=answer_board_rules,
)


# The fields of each issue's history its document shows as History turns.
ISSUE_EVENT_FIELDS = event_fields_option("github")


def _backport_refused(i: int, part: str, text: str) -> ValidationError:
    where = f"profile.backports[{i}].{part}"
    return ValidationError(f"{where}: {text}", reason="backport_rule_invalid", field=where)


@functools.lru_cache(maxsize=256)
def _backport_regex(pattern: str) -> Any:
    """A backport rule's pattern compiled under RE2, once a process, or the text of the
    refusal of one RE2 refuses or that compiles past its bounds
    (`reference_rules.compile_pattern`): the cache keeps a refusal too, so a stored rule
    this build cannot compile is not compiled again at every derive wave."""
    try:
        return reference_rules.compile_pattern(pattern, where="pattern")
    except ValidationError as e:
        return e.message.removeprefix("pattern: ")


def check_backports(rules: Sequence[BackportRule]) -> None:
    """Refuse a backport rule a derive would not run as written: a name an earlier rule
    has, no pattern, a `reference` that names no pattern of the rule, a pattern RE2
    refuses, and a `reference` pattern without a group named `n`. Each a ValidationError
    (422 `backport_rule_invalid`) whose `field` names the rule and its part at fault,
    `profile.backports[<i>].<part>`."""
    names: set[str] = set()
    for i, rule in enumerate(rules):
        if rule.name in names:
            raise _backport_refused(i, "name", f"{rule.name} is the name of an earlier rule")
        names.add(rule.name)
        patterns = {"head_branch": rule.head_branch, "title": rule.title}
        if not any(patterns.values()):
            raise _backport_refused(i, "head_branch", "a rule sets head_branch, title or both")
        if patterns[rule.reference] is None:
            raise _backport_refused(i, "reference", f"names {rule.reference}, which is not set")
        for part, pattern in patterns.items():
            if pattern is None:
                continue
            regex = _backport_regex(pattern)
            if isinstance(regex, str):
                raise _backport_refused(i, part, regex)
            if part == rule.reference and "n" not in regex.groupindex:
                raise _backport_refused(i, part, "holds no group named n for the original's number")


@dataclass(frozen=True, slots=True)
class CompiledBackport:
    """A backport rule with the patterns it sets compiled under RE2, by part
    (`head_branch`, `title`); `patterns` is None for a rule this build cannot compile."""

    rule: BackportRule
    patterns: Mapping[str, Any] | None


def compiled_backports(rules: Sequence[BackportRule]) -> tuple[CompiledBackport, ...]:
    """Each of `rules` with its patterns compiled (`_backport_regex`), in order."""
    out = []
    for rule in rules:
        parts = {"head_branch": rule.head_branch, "title": rule.title}
        patterns = {part: _backport_regex(p) for part, p in parts.items() if p is not None}
        loaded = not any(isinstance(r, str) for r in patterns.values())
        out.append(CompiledBackport(rule, patterns if loaded else None))
    return tuple(out)


def _labels_held(rule: BackportRule, held: frozenset[str]) -> bool:
    return all(f"{LABEL_TAG}{name}".casefold() in held for name in rule.labels)


def _matches(patterns: Mapping[str, Any], head: str, title: str) -> dict[str, Any] | None:
    """Each of a rule's compiled patterns by its part, matched: the head branch pattern
    against the whole head branch, the title pattern searched in the title; None when one
    does not match."""
    found = {
        part: regex.fullmatch(head) if part == "head_branch" else regex.search(title)
        for part, regex in patterns.items()
    }
    return found if found and all(found.values()) else None


def _group_n(match: Any) -> str:
    """The text of a match's group `n`; '' without a match or that group, which a rule's
    check refuses on apply."""
    try:
        return (match.group("n") or "") if match is not None else ""
    except IndexError:
        return ""


def backport_links(
    inp: DeriveInput, rules: Sequence[CompiledBackport], owner: str, repo: str, number: int
) -> Contribution:
    """The `backport_of` link from the pull request `owner/repo#number` to the original
    the first of its profile's backport rules (`rules`) that matches it names, in its own
    repository: a rule matches when its patterns do (`_matches`, the title without its
    `#<n> ` prefix) and the pull request carries each of its labels, in any case. The
    group `n` of the rule's `reference` pattern is the original's number: one that is no
    number of at most BACKPORT_NUMBER_DIGITS digits, 0, or not below this pull request's
    own (an original predates its backport), asserts nothing and is counted. A rule
    whose labels it carries and that this build cannot compile decides nothing: it is
    counted `backport_rule_unloadable`, no later rule is tried, and BACKPORT_ASSERTER is
    held, so the stored link stays until a build that runs the rule derives it."""
    if not rules:
        return Contribution()
    head = str(inp.metadata.get(HEAD_REF_KEY) or "")
    title = _TITLE_NUMBER.sub("", inp.title, count=1)
    held = frozenset(t.casefold() for t in inp.tags)
    for compiled in rules:
        rule = compiled.rule
        if not _labels_held(rule, held):
            continue
        if compiled.patterns is None:
            return Contribution(
                counts={"backport_rule_unloadable": 1}, held=frozenset({BACKPORT_ASSERTER})
            )
        found = _matches(compiled.patterns, head, title)
        if found is None:
            continue
        n = _group_n(found.get(rule.reference))
        if not (n.isascii() and n.isdigit()) or len(n) > BACKPORT_NUMBER_DIGITS:
            return Contribution(counts={"backport_reference_invalid": 1})
        if int(n) == number:
            return Contribution(counts={"backport_self": 1})
        if not 0 < int(n) < number:
            return Contribution(counts={"backport_reference_invalid": 1})
        auth, entry = decide(
            inp.profile.profile.trust, origin_of(inp, rule=BACKPORTS_RULE, field="")
        )
        link = LinkAssertion(
            relation="backport_of",
            from_address=inp.owner_address,
            to_address=pull_address(f"{owner}/{repo}", int(n)),
            basis=Basis.DECLARED,
            authority=auth,
            asserter=BACKPORT_ASSERTER,
            authority_rule=entry,
        )
        return Contribution(links=(link,))
    return Contribution()


def commit_aliases(
    inp: DeriveInput, full_name: str, commits_max: int
) -> tuple[tuple[AliasAssertion, ...], int]:
    """An `external_key` alias from the address of each commit the pull request's
    metadata lists (COMMITS_KEY) to the pull request, at most `commits_max`, and the
    commits left out: those past them and those its write counted (COMMITS_OMITTED_KEY).
    Only a full lower-case hash is aliased: an alias is an exact key."""
    listed = inp.metadata.get(COMMITS_KEY)
    shas = (
        [s for s in listed if isinstance(s, str) and SHA_RE.fullmatch(s)]
        if isinstance(listed, list)
        else []
    )
    stored = inp.metadata.get(COMMITS_OMITTED_KEY)
    omitted = max(0, len(shas) - commits_max) + (
        stored if type(stored) is int and stored > 0 else 0
    )
    aliases = tuple(
        AliasAssertion(commit_address(full_name, sha), inp.owner_address, AliasReason.EXTERNAL_KEY)
        for sha in shas[:commits_max]
    )
    return aliases, omitted


def derive_pull(
    inp: DeriveInput, *, commits_max: int, backports: Sequence[CompiledBackport]
) -> Contribution:
    """What a derive asserts of a pull request past its profile's rules: its commits'
    aliases (`commit_aliases`, at most `commits_max`) and, while `link_edges` is on, its
    backport link (`backport_links` under `backports`). Nothing for an issue, or for an
    item no sync wrote: no other writer may claim a commit."""
    found = _ADDRESS_RE.fullmatch(inp.owner_address)
    if not inp.writer_is_sync or found is None or found[3] != PULL_SEGMENT:
        return Contribution()
    owner, repo, number = found[1], found[2], int(found[4])
    aliases, omitted = commit_aliases(inp, f"{owner}/{repo}", commits_max)
    made = (
        backport_links(inp, backports, owner, repo, number)
        if inp.profile.profile.link_edges
        else Contribution()
    )
    counts = {**made.counts, "commits_omitted": omitted} if omitted else made.counts
    return replace(made, aliases=aliases, counts=counts)


def derive_extra(profile: SourceProfile) -> Callable[[DeriveInput], Contribution]:
    """The kind's own derive (`KindSpec.derive_extra`, `derive_pull`) for a source whose
    profile, the kind's defaults applied, is `profile`. Built on the event loop before a
    wave's contributors run, since they read only their input: the commit bound
    (`knowledge_change_alias_commits_max`) is read and the backport rules are compiled
    here."""
    return functools.partial(
        derive_pull,
        commits_max=settings.knowledge_change_alias_commits_max,
        backports=compiled_backports(profile.backports),
    )


# A pull request's state in its document's metadata (`github_pulls.pull_metadata`): open,
# closed or merged, the `state` facet's and the revalidator's input.
CHANGE_STATE_KEY: Final = "source_change_state"
# The rules a github source runs with its own (`source_profile.with_defaults`), each under
# an id a rule of the source's may take to replace it. No shipped extractor takes the id
# of a field rule or trust entry here, so a source that runs the shipped
# `closing_references` keeps the field rule `closes` and its trust entry. The facets of a
# pull request read the metadata its write stores (`github_pulls`); an issue stores none
# of those keys, so they give it no value. The field rules link a pull request to the
# issues it closes and an issue to the pull requests that close it (`fixed_by`, so both
# state one `fixes` link) and to the item it duplicates; the trust entries make these and
# a backport rule's links strong. `commit_references` links an item to each commit hash
# its text names, which a pull request's commit aliases resolve to it, in the container
# the container rule reads of the item's address.
DEFAULT_PROFILE = SourceProfile.model_validate(
    {
        "links": [
            {"id": "closes", "field": CLOSES_KEY, "relation": "fixes"},
            {"id": "closed_by", "field": CLOSED_BY_KEY, "relation": "fixed_by"},
            {"id": "duplicate_of", "field": DUPLICATE_OF_KEY, "relation": "duplicate_of"},
        ],
        "trust": [
            {"id": rule, "rule": rule}
            for rule in ("closes", "closed_by", "duplicate_of", BACKPORTS_RULE)
        ],
        "extractors": [{"default": "commit_references"}],
        "container": {
            "pattern": r"^github://(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?:issues|pull)/(?P<number>[0-9]+)$",
            "prefix": "github://{owner}/{repo}/issues/",
        },
        "facets": [
            {
                "id": f"github-{field}",
                "field": field,
                "type": kind,
                "rule": {"kind": "field", "path": path},
            }
            for field, kind, path in (
                ("state", "keyword", CHANGE_STATE_KEY),
                ("merged_at", "datetime", "source_merged_at"),
                ("base_ref", "keyword", "source_base_ref"),
                ("head_ref", "keyword", HEAD_REF_KEY),
                ("merge_commit", "keyword", "source_merge_commit"),
            )
        ],
    }
)


def _user_number(value: str) -> str:
    """A user's number as the API answers it, written plainly; '' for any other value."""
    return value if _USER_NUMBER_RE.fullmatch(value) else ""


SPEC = KindSpec(
    kind="github",
    item_types=tuple(ITEM_FIELDS["github"]),
    document_item_types=frozenset({ITEM_TYPE}),
    options=(AUTHOR_TAGS, PRIVATE_REPOSITORIES_ATTESTED, BOARD_RULES, ISSUE_EVENT_FIELDS),
    author_tags_default=frozenset({ITEM_TYPE}),
    ceiling=Terms("allowed"),
    capabilities=capabilities(
        listing="Y",
        list_changes="Y",
        removal_evidence="Y",
        complete_enumeration="Y",
        document_permissions="N",
        identities="N",
        service_auth="Y",
        live_ops="Y",
        revisions="Y",
        subscriptions="P",
    ),
    # Every copy is shown to the whole namespace, so it has no permission bound.
    lag=KindLag(
        freshness_target_s=FRESHNESS_TARGET_S["github"], deletion_s=26 * 3600, permissions_s=None
    ),
    facet_prefixes=FACET_PREFIXES,
    kind_tag_prefixes=(REPOSITORY_TAG, STATE_TAG, LABEL_TAG),
    document_id=document_id,
    synced_at=synced_at,
    # Each turn is keyed `uid:github:id:<n>`, never by login: a login finds the person's
    # change-history rows, and their issues and comments are found by that id.
    author_id_form=f"github:{USER_ID_PREFIX}<number>",
    author_id_prefix=USER_ID_PREFIX,
    author_id_of=_user_number,
    default_profile=DEFAULT_PROFILE,
    derive_extra=derive_extra,
    links_gate=GITHUB_LINKS_MIGRATION,
    numbered=NumberedItems(root=ADDRESS_ROOT, lower_cased=True),
)

__all__ = [
    "ADDRESS_ROOT",
    "BACKPORTS_RULE",
    "BACKPORT_ASSERTER",
    "BOARDS_PERMISSION",
    "BOARD_RULES",
    "BOARD_RULES_FORM",
    "BOARD_RULES_MAX",
    "BOARD_RULE_CHARS",
    "BOT_SUFFIX",
    "CHANGE_STATE_KEY",
    "CLOSED_BY_KEY",
    "CLOSED_UNMERGED",
    "CLOSES_KEY",
    "COMMITS_KEY",
    "COMMITS_OMITTED_KEY",
    "CREDENTIAL_FORM",
    "DEFAULT_PROFILE",
    "DUPLICATE_OF_KEY",
    "GITHUB_LINKS_MIGRATION",
    "HEAD_REF_KEY",
    "ISSUE_EVENT_FIELDS",
    "ITEM_TYPE",
    "LINK_HOSTS",
    "MAX_DOCUMENT_ID_CHARS",
    "PRIVATE_REPOSITORIES_ATTESTED",
    "PRIVATE_UNATTESTED",
    "PULLS_PERMISSION",
    "PULL_SEGMENT",
    "SHA_RE",
    "SPEC",
    "TIMELINE_TYPES",
    "USER_ID_PREFIX",
    "AppCredential",
    "CompiledBackport",
    "address",
    "answer_board_rules",
    "attestation",
    "attested",
    "attested_ids",
    "attested_sha256",
    "backport_links",
    "boards_readable",
    "check_backports",
    "comment_of",
    "commit_address",
    "commit_aliases",
    "compiled_backports",
    "derive_extra",
    "derive_pull",
    "document",
    "document_id",
    "duplicate_targets",
    "field_changes",
    "file_id",
    "history_of",
    "ignore_lists",
    "ignored",
    "ignored_label",
    "is_pull",
    "issue_facts",
    "link_addresses",
    "listed_login",
    "login_of",
    "node_metadata",
    "nodes_of",
    "non_human",
    "parse_attested",
    "parse_board_rules",
    "parse_credential",
    "pull_address",
    "pull_digest",
    "pulls_readable",
    "readable_id",
    "record_of",
    "ref_address",
    "ref_of",
    "repo_id_in",
    "repo_id_of",
    "repositories_of",
    "revision",
    "revision_digest",
    "synced_at",
    "tags",
    "takes_pulls",
    "timeline_types",
    "user_id_of",
]
