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
    """Create or replace a repository group: a named set of 2 to 16 code namespaces of one
    org. The caller must maintain (admin) every member, old and new."""

    org: str = ""
    repo_group: str = Field(pattern=GROUP_NAME_RE)
    # Code namespaces of the org, in the order replies list them; duplicates are dropped.
    members: list[Annotated[str, Field(max_length=MAX_MEMBER_CHARS)]] = Field(
        min_length=MIN_GROUP_MEMBERS, max_length=MAX_GROUP_MEMBERS
    )
    description: str = Field("", max_length=MAX_DESCRIPTION_CHARS)
    # The `version` the caller read; 0 = create only. None = replace unconditionally.
    if_version: int | None = Field(None, ge=0)


class CodeRepoGroupDeleteInput(BaseModel):
    """Delete a repository group. The caller must maintain (admin) every member."""

    org: str = ""
    repo_group: str = Field(pattern=GROUP_NAME_RE)


class CodeRepoGroupListInput(BaseModel):
    """The repository groups the caller can see: those with a member the caller reads."""

    org: str = ""
    # '' = every group the caller can see; else the groups holding this namespace.
    namespace: str = ""


class RepoGroup(BaseModel):
    repo_group: str
    # Members the caller can read or request, in stored order; hidden ones are counted only.
    members: list[str]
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
    group: RepoGroup
    # True when no live group had the name.
    created: bool
    # Members this call added and removed, in the order of the list each came from.
    added: list[str] = Field(default_factory=list)
    removed: list[str] = Field(default_factory=list)


class CodeRepoGroupDeleteOutput(BaseModel):
    repo_group: str
    deleted: bool
    # The members the group held, in stored order, so it can be set again.
    members: list[str] = Field(default_factory=list)
