"""The `github` kind: the issues of a source's repositories, each one document whose turns
are its body and its comments. Pure: no I/O. The client is `server.clients.github_issues`
and the turn `server.knowledge.app.source_sync_github`.

An issue lives at `github://<owner>/<repo>/issues/<number>`, its item id
`<owner>/<repo>#<number>`, the repository's name lower-cased in both. Its revision is its
`updated_at`, joined by the digest of its repository item's ignore lists once one is set,
so a change of the lists composes every issue again. A source reads through a GitHub App
installation that holds read access to issues and metadata and nothing more; a private
repository is read only once a person attests that the namespace's readers are its
intended audience (`private_repositories_attested`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from server.core.datetimes import parse_iso_aware, utc_now
from server.core.github_values import FeedInputError, positive_id
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    NativeDocument,
    OptionSpec,
    answer_attested,
    capabilities,
)
from server.knowledge.domain.kinds.issues import (
    ComposedIssue,
    IgnoreLists,
    IssueComment,
    IssueRecord,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import (
    GITHUB_SOURCE_MIGRATION,
    IGNORE_LISTS,
    ITEM_FIELDS,
    KnowledgeSource,
)

ADDRESS_ROOT = "github://"
ITEM_TYPE = "issue_thread"
REPOSITORY_TAG, STATE_TAG, LABEL_TAG = "repository:", "state:", "label:"
MAX_LABELS = 100  # not a setting: the API's own ceiling on an issue's labels
MAX_KEY_CHARS = 16 * 1024  # not a setting: a PEM private key, with room to spare
# How a participant's store id names GitHub's numeric user id, `id:<n>`: a form no login
# takes (a login holds no `:`), so the upstream id `github:id:<n>` is never a login's
# `github:<login>`, as the code plane's change history keys the same kind.
USER_ID_PREFIX = "id:"
# Both forms the App's settings page shows, its numeric id and its client id, sign its
# assertion.
_APP_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_ADDRESS_RE = re.compile(r"github://([^/#]+)/([^/#]+)/issues/([1-9][0-9]*)")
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


def file_id(full_name: str, number: int) -> str:
    """The item id an issue is listed and stored under: `<owner>/<repo>#<number>`."""
    return f"{full_name}#{number}"


def document_id(source_uri: str, metadata: Mapping[str, Any]) -> Mapping[str, str] | None:
    """`{owner, repo, number}` of an issue's address; None for any other address."""
    found = _ADDRESS_RE.fullmatch(source_uri)
    if found is None:
        return None
    return {"owner": found[1], "repo": found[2], "number": found[3]}


def synced_at(detail: Mapping[str, Any], source_uri: str) -> datetime | None:
    """When the issue's repository last started an incremental listing that reached its
    last page with no error (`listed_at`): every change before it is in its copy. None
    without that repository's entry."""
    found = document_id(source_uri, {})
    repositories = detail.get("github_repositories")
    if found is None or not isinstance(repositories, Mapping):
        return None
    entry = repositories.get(f"{found['owner']}/{found['repo']}")
    return parse_iso_aware(entry.get("listed_at")) if isinstance(entry, Mapping) else None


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


def ignore_digest(item: Mapping[str, Any]) -> str:
    """The first 8 hex of the SHA-256 of the repository item's three ignore lists, each
    sorted; '' while every one is empty."""
    lists = [sorted(item.get(k) or ()) for k in IGNORE_LISTS]
    if not any(lists):
        return ""
    return hashlib.sha256(json.dumps(lists).encode()).hexdigest()[:8]


def revision(updated_at: str, digest: str) -> str:
    """An issue's revision: its `updated_at`, then `#<digest>` once an ignore list is set."""
    return f"{updated_at}#{digest}" if digest else updated_at


def non_human(user: Mapping[str, Any] | None) -> bool:
    """A bot or App account: typed `Bot`, or a login ending `[bot]`."""
    if not isinstance(user, Mapping):
        return False
    kind = str(user.get("type") or user.get("__typename") or "")
    return kind == "Bot" or str(user.get("login") or "").endswith("[bot]")


def _login(user: Any) -> str:
    return str(user.get("login") or "") if isinstance(user, Mapping) else ""


def _labels(entry: Mapping[str, Any]) -> tuple[str, ...]:
    names = (str(lb.get("name") or "") for lb in entry.get("labels") or () if isinstance(lb, dict))
    return tuple(n for n in names if n)[:MAX_LABELS]


def ignored(entry: Mapping[str, Any], item: Mapping[str, Any]) -> Ignored:
    """Why the repository item's ignore lists keep a listed issue out: `label` for one of
    its labels, `issue_author` for its author; '' when neither does."""
    labels = {n.lower() for n in _labels(entry)}
    if not labels.isdisjoint(item.get("ignore_labels") or ()):
        return "label"
    if _login(entry.get("user")).lower() in set(item.get("ignore_issue_authors") or ()):
        return "issue_author"
    return ""


def _user_id(user: Any, key: str) -> str:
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
    entry: Mapping[str, Any], comments: Sequence[Mapping[str, Any]], full_name: str
) -> IssueRecord:
    """The issue as the composer reads it: each author named by login and keyed by the
    numeric user id (the issue's REST `user.id`, a comment author's `databaseId`) as
    `id:<n>`."""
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
        author=_login(user),
        author_id=_user_id(user, "id"),
        author_non_human=non_human(user),
        opened_at=_at(entry.get("created_at")),
        body=str(entry.get("body") or ""),
        comments=tuple(_comment(c) for c in comments),
    )


def _comment(node: Mapping[str, Any]) -> IssueComment:
    author = node.get("author")
    return IssueComment(
        author=_login(author),
        author_id=_user_id(author, "databaseId"),
        non_human=non_human(author),
        created_at=_at(node.get("createdAt")),
        url=str(node.get("url") or ""),
        body=str(node.get("body") or ""),
        hidden=bool(node.get("isMinimized")),
    )


def ignore_lists(record: IssueRecord, item: Mapping[str, Any]) -> IgnoreLists:
    """The composer's ignore lists for an issue `ignored` let through: the item's ignored
    commenters, in the record's own spellings of their logins (the item holds them
    lower-cased, and the composer matches whole and in case). Its labels and author were
    checked before its comments were read, so the composer never drops the issue."""
    commenters = set(item.get("ignore_comment_authors") or ())
    return IgnoreLists(
        comment_authors=frozenset(
            c.author for c in record.comments if c.author.lower() in commenters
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
) -> NativeDocument:
    """The issue's document: titled `#<n> <title>`, dated by its exact creation and change
    times. `unread_comments` are the oldest ones the comment read left out, counted with
    those the composer cut for size."""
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
        author=_login(user),
        author_kind="bot" if non_human(user) else "person",
        status="current",
        item_type=ITEM_TYPE,
        turn_map=composed.turn_map(topic=title, item_time=modified or utc_now()),
        access=None,
        counts={**composed.dropped, "cut_comments": composed.cut_comments + unread_comments},
    )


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


def readable_id(detail: Mapping[str, Any], key: str, kind_options: Mapping[str, Any]) -> int | None:
    """GitHub's id of the repository `key` (`repo_id_in`) when its issues are read as a turn
    reads them: its last turn found it public, or the stored attestation covers its id
    (`attested_ids`). None otherwise, for an entry that records no privacy too: a
    repository made private, or made again as private, after a person's statement is
    never read. An entry left `private_unattested` is not public whatever its `private`
    says, since a turn that records no privacy keeps the one an earlier turn wrote."""
    repo_id = repo_id_in(detail, key)
    if repo_id is None:
        return None
    entry = detail["github_repositories"][key]
    public = entry.get("private") is False and entry.get("status_reason") != "private_unattested"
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

SPEC = KindSpec(
    kind="github",
    item_types=tuple(ITEM_FIELDS["github"]),
    document_item_types=frozenset({ITEM_TYPE}),
    options=(AUTHOR_TAGS, PRIVATE_REPOSITORIES_ATTESTED),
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
    # Each turn is keyed `uid:github:id:<n>`, a key the person preview does not match yet:
    # a person's issues and comments are found by their login given as a name, which takes
    # a login of at least `person_hash.MIN_NAME_CHARS` letters.
    authors_unkeyed=True,
)

__all__ = [
    "ADDRESS_ROOT",
    "CREDENTIAL_FORM",
    "ITEM_TYPE",
    "PRIVATE_REPOSITORIES_ATTESTED",
    "SPEC",
    "USER_ID_PREFIX",
    "AppCredential",
    "address",
    "attestation",
    "attested",
    "attested_ids",
    "attested_sha256",
    "document",
    "document_id",
    "file_id",
    "ignore_digest",
    "ignore_lists",
    "ignored",
    "non_human",
    "parse_attested",
    "parse_credential",
    "readable_id",
    "record_of",
    "repo_id_in",
    "repo_id_of",
    "repositories_of",
    "revision",
    "synced_at",
    "tags",
]
