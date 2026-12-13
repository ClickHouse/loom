"""Repository groups: `code.repo_group.list`, `code.repo_group.set` and
`code.repo_group.delete`.

A repository group is a named set of 2 to 16 code namespaces of one org. A maintainer
(admin) of every member creates, edits and deletes it; anyone who reads a member sees
it, with the members they cannot read named only when the directory lists them as
request-only, and the ones they cannot see counted.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field

from server.code.domain.repo_groups import (
    GROUP_NAME_RE,
    MAX_DESCRIPTION_CHARS,
    MAX_GROUP_MEMBERS,
    MAX_MEMBER_CHARS,
    MIN_GROUP_MEMBERS,
)


class CodeRepoGroupSetInput(BaseModel):
    """A maintainer (admin) of every member, old and new, creates or replaces a repository
    group: a named set of 2 to 16 code namespaces of one org."""

    org: str = ""
    # The group's name: lowercase letters, digits and `-`, starting with a letter or a
    # digit, at most 63 characters.
    repo_group: str = Field(pattern=GROUP_NAME_RE)
    # Code namespaces of the org, in the order replies list them; duplicates are dropped.
    members: list[Annotated[str, Field(max_length=MAX_MEMBER_CHARS)]] = Field(
        min_length=MIN_GROUP_MEMBERS, max_length=MAX_GROUP_MEMBERS
    )
    # What the group is for, at most 280 characters; it replaces the stored one, and ''
    # (the default) leaves the group without one.
    description: str = Field("", max_length=MAX_DESCRIPTION_CHARS)
    # The version the caller read: 0 creates only, a version replaces only that version,
    # and None (the default) replaces whatever is stored.
    if_version: int | None = Field(None, ge=0)


class CodeRepoGroupDeleteInput(BaseModel):
    """A maintainer (admin) of every member deletes a repository group."""

    org: str = ""
    # The name of the group to delete.
    repo_group: str = Field(pattern=GROUP_NAME_RE)


class CodeRepoGroupListInput(BaseModel):
    """The repository groups the caller can see: those with a member the caller reads."""

    org: str = ""
    # '' = every group the caller can see; else the groups holding this code namespace.
    member: str = ""


class RepoGroup(BaseModel):
    # The group's name, unique in the org.
    repo_group: str
    # Members the caller can read or request, in stored order; hidden ones are counted only.
    members: list[str]
    # What the group is for; '' when it has no description.
    description: str = ""
    # The caller reads every indexed member.
    readable: bool
    # Admin on every member, those no longer indexed included: code.repo_group.set and
    # delete work.
    maintainer: bool
    # Request-only members: the caller can ask a maintainer for access to each.
    unreadable: list[str] = Field(default_factory=list)
    # Members the caller cannot see, counted and never named.
    hidden_members: int = 0
    # Members no longer configured; every op skips them.
    not_indexed: int = 0
    # The stored version; code.repo_group.set takes it as `if_version`.
    version: int = 0
    # When the group last changed (ISO-8601 UTC).
    updated_at: str = ""


class CodeRepoGroupListOutput(BaseModel):
    # Sorted by name.
    groups: list[RepoGroup]


class CodeRepoGroupSetOutput(BaseModel):
    # The group as written: the caller reads and maintains every member.
    group: RepoGroup
    # True when no live group had the name (a deleted group's name counts as free).
    created: bool
    # Members this call added, in the order they were sent.
    added: list[str] = Field(default_factory=list)
    # Members this call removed, in the order they were stored.
    removed: list[str] = Field(default_factory=list)


class CodeRepoGroupDeleteOutput(BaseModel):
    # The name of the deleted group.
    repo_group: str
    # True once the group is deleted; a name no live group has answers 404 instead.
    deleted: bool
    # The members the group held, in stored order, so it can be set again.
    members: list[str] = Field(default_factory=list)
