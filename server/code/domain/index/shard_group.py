"""Shard group names: the group an entry runs in and the groups a workers pod serves.

An entry names one group (`RepoConfig.shard_group`); "" and `default` both name the default
group, which the code stores as "". A workers pod serves the groups of `code_shard_groups`
(a comma list), the default group alone when it is empty.
"""

from __future__ import annotations

import re

DEFAULT = "default"
NAME = r"[a-z0-9][a-z0-9._-]{0,31}"
_NAME = re.compile(rf"^{NAME}$")


def normalize(raw: object) -> str:
    """The stored name of a group: "" for the default group (empty or `default`).
    ValueError for a name outside `NAME`."""
    name = str(raw or "").strip()
    if name in ("", DEFAULT):
        return ""
    if not _NAME.match(name):
        raise ValueError(
            f"shard group {name!r} is not 1 to 32 lower-case letters, digits, '.', '_' or '-' "
            "that begin with a letter or digit"
        )
    return name


def parse_list(raw: str) -> tuple[str, ...]:
    """The groups of a comma list, each once, in order; ("",) for an empty list. ValueError
    for a name outside `NAME`."""
    out: list[str] = []
    for part in str(raw or "").split(","):
        if not part.strip():
            continue
        name = normalize(part)
        if name not in out:
            out.append(name)
    return tuple(out) or ("",)


def first(raw: str) -> str:
    """The first group of a comma list: the group an operator entry takes when it names none."""
    return parse_list(raw)[0]


def label(group: str) -> str:
    """A group's name as an operator reads it."""
    return group or DEFAULT
