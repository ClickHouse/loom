"""Which chunks and document rows a knowledge read serves.

ClickHouse reads a chunk as live until something retires it, so it also reads as live
the older version's chunks while their retirement is still owed, a deleted document's
while its tombstone is, and the chunks a write inserted before its commit (one still to
commit, one refused, one whose cleanup failed). Under the Postgres authority the head
says which of them it serves; under the ClickHouse authority the newest version among
the chunks a read ranked is served (`behind_newest`):
docs/architecture/storage-authority.md, "Knowledge search".
"""

from __future__ import annotations

from collections.abc import Iterable, Set
from typing import NamedTuple


class Serving(NamedTuple):
    """What a source's head serves: whether it is deleted, its revision, and the
    revision and version of the last commit that inserted its chunks (None when no
    commit recorded them: a head of a build that does not, or one whose writes inserted
    no chunks). The two are written together: both None or both set."""

    deleted: bool
    revision: int
    chunks_revision: int | None
    chunks_version: int | None


def serves(head: Serving | None, revision: int, doc_version: int) -> bool:
    """Whether a chunk written as `revision` (0: a chunk that recorded none) at
    `doc_version` is the head's. A source with no head (a document written before its
    namespace had heads) serves what ClickHouse holds."""
    if head is None:
        return True
    if head.deleted:
        return False
    if revision and revision != head.revision:
        return False
    # Recorded for this revision only: a commit that does not record them (a build that
    # does not) leaves the ones of an earlier revision, which say nothing about this one.
    if head.chunks_revision == head.revision:
        return doc_version == head.chunks_version
    return True


def serves_document(head: Serving | None, revision: int) -> bool:
    """Whether a source's head serves a loom.documents row written as `revision` (0: a row
    no write numbered): every row of a source with no head, none of a deleted head, else the
    head's revision only (a row of an older revision is behind the head)."""
    if head is None:
        return True
    if head.deleted:
        return False
    return not revision or revision == head.revision


def behind_newest(versions: Iterable[tuple[str, str, int]]) -> list[bool]:
    """For each `(namespace, source_uri, doc_version)`, in order, whether the list holds
    a higher `doc_version` of the same `(namespace, source_uri)`: a chunk of a version a
    write is replacing, read as live until its retirement lands. An address keeps the
    chunks of its highest version, so none loses every chunk, and a chunk that recorded
    no version (0) is older than any numbered one."""
    listed = list(versions)
    newest: dict[tuple[str, str], int] = {}
    for namespace, source_uri, doc_version in listed:
        key = (namespace, source_uri)
        if doc_version > newest.get(key, -1):
            newest[key] = doc_version
    return [v < newest[(namespace, source_uri)] for namespace, source_uri, v in listed]


def served_name(chunks: Iterable[tuple[str, int]]) -> str | None:
    """Of the `(namespace, doc_version)` of the served chunks at one address, the name
    whose document a read of the address serves: the one holding the highest version.
    The target and its derived shadow each hold a document there when a person's kept
    document stands beside the shared one, and a read serves the newest the request
    admits (`source_claims.served_document`). None for no chunk."""
    return max(chunks, key=lambda c: c[1], default=(None, 0))[0]


def in_history_of(name: str, stored_in: str, live: Set[str]) -> bool:
    """Whether an ingestion stored under `stored_in` at an address is in the history of
    the document stored under `name` there, given the names that hold a live document at
    the address (`live`): one of its own name, or of a name that holds none, where a
    document that moved between the target and its derived shadow (a labelled write over
    an unlabelled one) left its earlier ingestions. A person's kept document and the
    shared one beside it each hold a live document, so each keeps its own."""
    return stored_in == name or stored_in not in live
