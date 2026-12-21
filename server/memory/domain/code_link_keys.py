"""The keys of a memory's links to code, of its PR and issue refs, of the link
worker's queue, and of its cursors over Postgres revisions."""

from __future__ import annotations

from urllib.parse import unquote

from server.core.state_keys import key_part

# a memory's identity: the columns a link and a queued write name it by
IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
# a link's sort key
LINK_KEY = ("org", "code_namespace", "path", "qualified_name", "namespace", "memory_id")
# an event ref's sort key (loom.memory_event_refs)
REF_KEY = ("org", "namespace", "memory_id", "code_namespace", "ref")
# a queued write's position: (queued_at µs, version, *IDENTITY)
QueuePosition = tuple[int, int, str, str, str, str, str, str]

# Under Postgres, the link worker's keys in its state namespace (org ''): a namespace's
# cursor over its revisions, and a range of loom.memory to rescan, of one namespace or,
# with namespace '', of the whole org (`server.memory.app.code_link_cursors`). A key
# holds each name as `key_part` writes it, so it names one scope.
SEQ_PREFIX = "seq/"
RESCAN_PREFIX = "rescan/"


def _key(prefix: str, org: str, namespace: str) -> str:
    return f"{prefix}{key_part(org)}/{key_part(namespace)}"


def seq_key(org: str, namespace: str) -> str:
    return _key(SEQ_PREFIX, org, namespace)


def rescan_key(org: str, namespace: str = "") -> str:
    return _key(RESCAN_PREFIX, org, namespace)


def scope_of(key: str, prefix: str) -> tuple[str, str] | None:
    """The (org, namespace) a `seq/` or `rescan/` key names, namespace '' for an org; None
    for a key these builders do not write for it. That is the key a build that joins the
    names as they are wrote for a name that holds `/` or `%`: its scope cannot be told."""
    org, _, namespace = key[len(prefix) :].partition("/")
    scope = unquote(org), unquote(namespace)
    return scope if _key(prefix, *scope) == key else None
