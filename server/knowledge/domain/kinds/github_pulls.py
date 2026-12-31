"""A GitHub pull request as one document of the `github` kind: its detail as the client
reads it (`detail_of`), composed as an issue is (`kinds.issues.compose_issue`) with its
reviews among its comments, and the metadata its default facets read
(`github.DEFAULT_PROFILE`). Pure: no I/O.

A review is a turn when it says something: its body under a line that names its verdict,
or the verdict alone for an approval or a request for changes with no body. A pending
review, which only its author sees, and a comment or dismissed review with no body are
left out, and so are review comments on lines of code, which are never read. The document
stores the SHA-256 of its composed text (`TEXT_DIGEST_KEY`), so a later read of the same
pull request can tell whether its text changed though its `updated_at` did not, and the
issues it closes and its commits (`change_facts`), which the kind's default rules and its
derive turn into links and aliases (`github.derive_extra`).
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
    CLOSES_KEY,
    COMMITS_KEY,
    COMMITS_OMITTED_KEY,
    HEAD_REF_KEY,
    ITEM_TYPE,
    LABEL_TAG,
    MAX_LABELS,
    REPOSITORY_TAG,
    SHA_RE,
    STATE_TAG,
    address,
    comment_of,
    file_id,
    login_of,
    node_metadata,
    nodes_of,
    non_human,
    pull_address,
    ref_of,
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
    head_commit: str = ""  # the head branch's latest commit; '' when not answered
    # The addresses of the issues it closes, each in its own repository, sorted.
    closes: tuple[str, ...] = ()
    commits: tuple[str, ...] = ()  # its commits read, newest first
    commits_unread: int = 0  # the oldest commits the read left out


def _unread(connection: Any, read: int) -> int:
    total = connection.get("totalCount") if isinstance(connection, Mapping) else None
    return max(0, total - read) if type(total) is int else 0


def _text(node: Mapping[str, Any], key: str) -> str:
    value = node.get(key)
    return value if isinstance(value, str) else ""


def _commit_oid(node: Mapping[str, Any]) -> str:
    commit = node.get("commit")
    return _text(commit, "oid") if isinstance(commit, Mapping) else ""


def detail_of(node: Mapping[str, Any]) -> PullDetail:
    """The `pullRequest` node of a detail query (`github_issues.pull_detail`, which
    answers only one with a number), its `comments.nodes` every comment the client read,
    oldest first, and its `commits.nodes` every commit it read, oldest first."""
    comments, reviews = nodes_of(node.get("comments")), nodes_of(node.get("reviews"))
    commits = [oid for n in nodes_of(node.get("commits")) if (oid := _commit_oid(n))]
    closing = nodes_of(node.get("closingIssuesReferences"))
    names = (_text(n, "name") for n in nodes_of(node.get("labels")))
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
        head_commit=_text(node, "headRefOid"),
        closes=tuple(sorted({address(*r) for n in closing if (r := ref_of(n))})),
        commits=tuple(reversed(commits)),
        commits_unread=_unread(node.get("commits"), len(commits)),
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


def change_facts(d: PullDetail, *, commits_max: int) -> dict[str, Any]:
    """What the pull request's document stores of the issues it closes while it is open
    or merged, since one closed unmerged closes nothing (CLOSES_KEY), and of its commits:
    its merge commit, its head commit, then its other commits, newest first, each once,
    lower-cased and only as a full hash, at most `commits_max` (COMMITS_KEY), and how
    many of them that and the read left out (COMMITS_OMITTED_KEY). A fact with no value
    is left out."""
    shas = (s.lower() for s in (d.merge_commit, d.head_commit, *d.commits))
    commits = list(dict.fromkeys(s for s in shas if SHA_RE.fullmatch(s)))
    facts: dict[str, Any] = {
        # `state` is open, closed or merged: closed is closed unmerged
        CLOSES_KEY: list(d.closes) if d.state != "closed" else [],
        COMMITS_KEY: commits[:commits_max],
        COMMITS_OMITTED_KEY: max(0, len(commits) - commits_max) + d.commits_unread,
    }
    return {k: v for k, v in facts.items() if v}


def text_digest(text: str) -> str:
    """The SHA-256 a pull request's document stores of its composed `text`
    (TEXT_DIGEST_KEY)."""
    return sha256_text(text)


def pull_metadata(d: PullDetail, text: str, *, commits_max: int) -> dict[str, Any]:
    """What the pull request's document stores of it: its node id, state, draft flag,
    branches and, once merged, when and its merge commit, the SHA-256 of its composed
    `text`, and the issues it closes and its commits (`change_facts`); a fact it does not
    have is left out."""
    facts = {
        CHANGE_STATE_KEY: d.state,
        "source_draft": "true" if d.draft else "false",
        "source_merged_at": d.merged_at,
        "source_base_ref": d.base_ref,
        HEAD_REF_KEY: d.head_ref,
        "source_merge_commit": d.merge_commit,
        TEXT_DIGEST_KEY: text_digest(text),
    }
    stated = {k: v for k, v in facts.items() if v}
    return node_metadata(d.node_id) | stated | change_facts(d, commits_max=commits_max)


def pull_document(
    d: PullDetail, composed: ComposedIssue, full_name: str, *, revision: str, commits_max: int
) -> NativeDocument:
    """The pull request's document at `revision`, the one its listing gave
    (`github.revision`), so the next listing compares like with like: titled
    `#<n> <title>`, dated by its exact creation and change times, with at most
    `commits_max` of its commits (`change_facts`). Its counts hold the comments and
    reviews the read left out with the comments the composer cut for size."""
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
        metadata=pull_metadata(d, composed.text, commits_max=commits_max),
    )


__all__ = [
    "TEXT_DIGEST_KEY",
    "PullDetail",
    "change_facts",
    "detail_of",
    "extra_head",
    "pull_document",
    "pull_metadata",
    "pull_record_of",
    "pull_tags",
    "review_turn",
    "text_digest",
]
