"""A GitHub pull request as one document of the `github` kind: its detail as the client
reads it (`detail_of`), composed as an issue is (`kinds.issues.compose_issue`) with its
reviews among its comments, and the metadata its default facets read
(`github.DEFAULT_PROFILE`). Pure: no I/O.

A review is a turn when it says something: its body under a line that names its verdict,
or the verdict alone for an approval or a request for changes with no body. A pending
review, which only its author sees, and a comment or dismissed review with no body are
left out, and so are review comments on lines of code, which are never read. The document
stores the SHA-256 of its composed text (`TEXT_DIGEST_KEY`), so a later read of the same
pull request can tell whether its text changed though its `updated_at` did not.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from server.core.datetimes import parse_iso_aware, utc_now
from server.core.hashing import sha256_text
from server.knowledge.domain.kinds.base import NativeDocument
from server.knowledge.domain.kinds.github import (
    CHANGE_STATE_KEY,
    ITEM_TYPE,
    LABEL_TAG,
    MAX_LABELS,
    REPOSITORY_TAG,
    STATE_TAG,
    comment_of,
    file_id,
    login_of,
    node_metadata,
    non_human,
    pull_address,
    user_id_of,
)
from server.knowledge.domain.kinds.issues import (
    ComposedIssue,
    IssueComment,
    IssueRecord,
    clean_markdown,
)

# The composed text's SHA-256: what a read that did not go through the listing compares.
TEXT_DIGEST_KEY: Final = "source_text_sha256"
# A review's verdict as its turn names it; a pending review is no turn.
_VERDICTS: Final[Mapping[str, str]] = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "changes requested",
    "COMMENTED": "commented",
    "DISMISSED": "dismissed",
}
# The verdicts that are a turn with no body.
_SAID_ALONE: Final = frozenset({"APPROVED", "CHANGES_REQUESTED"})


@dataclass(frozen=True, slots=True)
class PullDetail:
    """One pull request as its detail query answered it."""

    node_id: str  # GitHub's node id of the pull request, which no move changes
    number: int
    title: str
    body: str
    url: str
    state: str  # open, closed or merged
    draft: bool
    created_at: str
    updated_at: str
    merged_at: str  # '' while it is not merged
    base_ref: str
    head_ref: str
    merge_commit: str  # the merge commit's id; '' while it is not merged
    author: Mapping[str, Any]
    labels: tuple[str, ...]
    comments: tuple[Mapping[str, Any], ...]  # the comments read, oldest first
    reviews: tuple[Mapping[str, Any], ...]  # the reviews read
    unread: int  # the oldest comments and reviews the read left out


def _nodes(connection: Any) -> tuple[Mapping[str, Any], ...]:
    nodes = connection.get("nodes") if isinstance(connection, Mapping) else None
    return tuple(n for n in nodes or () if isinstance(n, Mapping))


def _unread(connection: Any, read: int) -> int:
    total = connection.get("totalCount") if isinstance(connection, Mapping) else None
    return max(0, total - read) if type(total) is int else 0


def _text(node: Mapping[str, Any], key: str) -> str:
    value = node.get(key)
    return value if isinstance(value, str) else ""


def detail_of(node: Mapping[str, Any]) -> PullDetail:
    """The `pullRequest` node of a detail query (`github_issues.pull_detail`, which
    answers only one with a number), its `comments.nodes` every comment the client read,
    oldest first."""
    comments, reviews = _nodes(node.get("comments")), _nodes(node.get("reviews"))
    names = (_text(n, "name") for n in _nodes(node.get("labels")))
    merged = node.get("mergeCommit")
    author = node.get("author")
    return PullDetail(
        node_id=_text(node, "id"),
        number=int(node["number"]),
        title=_text(node, "title"),
        body=_text(node, "body"),
        url=_text(node, "url"),
        state=_text(node, "state").lower(),
        draft=node.get("isDraft") is True,
        created_at=_text(node, "createdAt"),
        updated_at=_text(node, "updatedAt"),
        merged_at=_text(node, "mergedAt"),
        base_ref=_text(node, "baseRefName"),
        head_ref=_text(node, "headRefName"),
        merge_commit=_text(merged, "oid") if isinstance(merged, Mapping) else "",
        author=author if isinstance(author, Mapping) else {},
        labels=tuple(n for n in names if n)[:MAX_LABELS],
        comments=comments,
        reviews=reviews,
        unread=_unread(node.get("comments"), len(comments))
        + _unread(node.get("reviews"), len(reviews)),
    )


def review_turn(review: Mapping[str, Any]) -> IssueComment | None:
    """A review as a turn at its submission: `Review (<verdict>):` over its body, or
    `Review (<verdict>).` alone for an approval or a request for changes with no body;
    None for a pending review, one never submitted, and a comment or dismissed review
    with no body."""
    state = _text(review, "state")
    verdict = _VERDICTS.get(state)
    submitted = parse_iso_aware(review.get("submittedAt"))
    if verdict is None or submitted is None:
        return None
    body = _text(review, "body")
    if clean_markdown(body).strip():
        said = f"Review ({verdict}):\n\n{body}"
    elif state in _SAID_ALONE:
        said = f"Review ({verdict})."
    else:
        return None
    author = review.get("author")
    return IssueComment(
        author=login_of(author),
        author_id=user_id_of(author, "databaseId"),
        non_human=non_human(author if isinstance(author, Mapping) else None),
        created_at=submitted,
        url=_text(review, "url"),
        body=said,
        hidden=False,
    )


def extra_head(d: PullDetail) -> tuple[tuple[str, str], ...]:
    """The head lines a pull request adds to an issue's: its branches, and once merged,
    when and its merge commit."""
    return (
        ("Pull request", f"{d.base_ref} ← {d.head_ref}"),
        *((("Merged", d.merged_at),) if d.merged_at else ()),
        *((("Merge commit", d.merge_commit),) if d.merge_commit else ()),
    )


def pull_record_of(d: PullDetail, full_name: str) -> IssueRecord:
    """The pull request as the composer reads it: its comments and its reviews that are
    turns (`review_turn`) as its comments, each author keyed as an issue's are."""
    reviews = (t for r in d.reviews if (t := review_turn(r)) is not None)
    return IssueRecord(
        number=f"#{d.number}",
        title=d.title,
        url=d.url,
        container_label="Repository",
        container=full_name,
        state=f"{d.state} (draft)" if d.draft and d.state == "open" else d.state,
        labels=d.labels,
        author=login_of(d.author),
        author_id=user_id_of(d.author, "databaseId"),
        author_non_human=non_human(d.author),
        opened_at=parse_iso_aware(d.created_at) or utc_now(),
        body=d.body,
        comments=(*(comment_of(c) for c in d.comments), *reviews),
        extra_head=extra_head(d),
    )


def pull_tags(d: PullDetail, full_name: str) -> tuple[str, ...]:
    """The pull request's own tags: its repository, its state and each of its labels."""
    return (
        f"{REPOSITORY_TAG}{full_name}",
        *((f"{STATE_TAG}{d.state}",) if d.state else ()),
        *(f"{LABEL_TAG}{name}" for name in d.labels),
    )


def pull_metadata(d: PullDetail, text: str) -> dict[str, str]:
    """What the pull request's document stores of it: its node id, state, draft flag,
    branches and, once merged, when and its merge commit, and the SHA-256 of its composed
    `text`; a fact it does not have is left out."""
    facts = {
        CHANGE_STATE_KEY: d.state,
        "source_draft": "true" if d.draft else "false",
        "source_merged_at": d.merged_at,
        "source_base_ref": d.base_ref,
        "source_head_ref": d.head_ref,
        "source_merge_commit": d.merge_commit,
        TEXT_DIGEST_KEY: sha256_text(text),
    }
    return node_metadata(d.node_id) | {k: v for k, v in facts.items() if v}


def pull_document(
    d: PullDetail, composed: ComposedIssue, full_name: str, *, revision: str
) -> NativeDocument:
    """The pull request's document at `revision`, the one its listing gave
    (`github.revision`), so the next listing compares like with like: titled
    `#<n> <title>`, dated by its exact creation and change times. Its counts hold the
    comments and reviews the read left out with the comments the composer cut for size."""
    modified = parse_iso_aware(d.updated_at)
    return NativeDocument(
        source_uri=pull_address(full_name, d.number),
        item_id=file_id(full_name, d.number),
        title=f"#{d.number} {d.title}",
        text=composed.text,
        link=d.url,
        tags=pull_tags(d, full_name),
        revision=revision,
        ingested_format="markdown",
        modified_at=modified,
        created_at=parse_iso_aware(d.created_at),
        author=login_of(d.author),
        author_kind="bot" if non_human(d.author) else "person",
        status="current",
        item_type=ITEM_TYPE,
        turn_map=composed.turn_map(topic=d.title, item_time=modified or utc_now()),
        access=None,
        counts={**composed.dropped, "cut_comments": composed.cut_comments + d.unread},
        metadata=pull_metadata(d, composed.text),
    )


__all__ = [
    "TEXT_DIGEST_KEY",
    "PullDetail",
    "detail_of",
    "extra_head",
    "pull_document",
    "pull_metadata",
    "pull_record_of",
    "pull_tags",
    "review_turn",
]
