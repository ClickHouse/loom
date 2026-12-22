"""A worker state key of an org and a namespace.

A worker keeps its cursors as rows of `loom.code_index_state` under org '' and a state
namespace of its own, each under a key that joins a prefix, an org name and a namespace
name with `/`. Either name may hold `/`, so a key writes its org through `key_part` and
its namespace, last, as it is: the first `/` after the prefix ends the org's part, no two
scopes share a key, and the key of an org whose name holds neither `/` nor `%` is the
two names joined as they are.
"""

from __future__ import annotations

from urllib.parse import unquote


def key_part(name: str) -> str:
    """`name` as the org's part of a key: `%` written `%25` and `/` written `%2F`, every
    other character as it is, so a name that holds neither is its own part and `unquote`
    gives the name back."""
    return name.replace("%", "%25").replace("/", "%2F")


def org_parts(org: str) -> tuple[str, ...]:
    """The spellings of `org`'s part that a key of it can hold: as `key_part` writes it
    and, where the name holds `/` or `%`, as the name is, which is how a build that
    writes names as they are keeps its keys. A reader that must reach every key of the
    org sends its read once for each. A key under the second spelling can be another
    org's: `a/b` as it is opens the keys of an org `a` whose namespace starts with `b`."""
    return tuple(dict.fromkeys((key_part(org), org)))


def scope_key(prefix: str, org: str, namespace: str) -> str:
    """The key of (org, namespace) under `prefix`, which ends with `/`."""
    return f"{prefix}{key_part(org)}/{namespace}"


def scope_of(key: str, prefix: str) -> tuple[str, str] | None:
    """The (org, namespace) `key` names under `prefix`, split at its first `/`; None for a
    key `scope_key` does not write, whose first part is no org's."""
    part, _, namespace = key[len(prefix) :].partition("/")
    scope = unquote(part), namespace
    return scope if scope_key(prefix, *scope) == key else None
