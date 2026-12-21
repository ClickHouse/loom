"""A name's part of a worker state key.

A worker keeps its cursors as rows of `loom.code_index_state` under org '' and a state
namespace of its own, each under a key that joins a prefix and the names of its scope
with `/`. An org name and a namespace name may hold `/`, so a key that joins two names
writes each through `key_part`: two scopes never share a key, and the key names its scope
whichever characters the names hold. `urllib.parse.unquote` of one part gives its name
back.
"""

from __future__ import annotations


def key_part(name: str) -> str:
    """`name` as one part of a worker state key: `%` written `%25` and `/` written `%2F`,
    every other character as it is, so a name that holds neither is its own part."""
    return name.replace("%", "%25").replace("/", "%2F")
