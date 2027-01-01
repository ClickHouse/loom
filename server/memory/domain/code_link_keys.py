"""The keys of a memory's links to code, of its PR and issue refs, of the link
worker's queue, and of its cursors over Postgres revisions."""

from __future__ import annotations

from server.core.state_keys import scope_key

# a memory's identity: the columns a link and a queued write name it by
IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
# the identity's columns a sort key ends with, after the memory's name and id: a copy
# restored into its namespace under another agent keeps each memory's id
WRITER = ("agent", "user_id", "session_id", "memory_key")
# A link's place and memory: the sort key less the writer, where a page of links in key
# order starts and ends (a page ends with every link of its last place and memory, so the
# cursor names no writer)
LINK_KEY = ("org", "code_namespace", "path", "qualified_name", "namespace", "memory_id")
# a link's sort key (loom.memory_code_links): one row per stored memory
LINK_SORT_KEY = (*LINK_KEY, *WRITER)
# an event ref's place and memory, and its sort key (loom.memory_event_refs)
REF_KEY = ("org", "namespace", "memory_id", "code_namespace", "ref")
REF_SORT_KEY = (*REF_KEY, *WRITER)
# a queued write's position: (queued_at µs, version, *IDENTITY)
QueuePosition = tuple[int, int, str, str, str, str, str, str]

# Under Postgres, the link worker's keys in its state namespace (org ''): a namespace's
# cursor over its revisions, and a range of loom.memory to rescan, of one namespace or,
# with namespace '', of the whole org (`server.memory.app.code_link_cursors`). Each is
# the key `state_keys.scope_key` writes, which names one scope.
SEQ_PREFIX = "seq/"
RESCAN_PREFIX = "rescan/"


def seq_key(org: str, namespace: str) -> str:
    return scope_key(SEQ_PREFIX, org, namespace)


def rescan_key(org: str, namespace: str = "") -> str:
    return scope_key(RESCAN_PREFIX, org, namespace)
