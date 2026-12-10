"""The state of a namespace's shared documents by address: what a reader that holds a
stored reference to a document compares it with. No title and no text is read."""

from __future__ import annotations

from collections.abc import Iterable
from typing import NamedTuple

from server.core import ch_params
from server.knowledge.app import copy_freshness


class HeadState(NamedTuple):
    """A shared document's head: its row version, its stored `content_sha256` over the
    title and the text ('' on a row stored without one) and whether it is deleted."""

    version: int
    content_sha256: str
    deleted: bool


async def head_states(org: str, namespace: str, keys: Iterable[str]) -> dict[str, HeadState]:
    """The head of each shared document of the namespace among `keys`, a deleted head
    included and marked. A key with no row is absent, and so are a key whose head
    belongs to one user and a copy of an assigned source nobody verified within the
    bound: a caller cannot tell either from an address that holds nothing. The keys are
    read where their last write is, one statement for each list of keys a parameter
    carries, one after the other."""
    from server.core.ch import own_write_reads
    from server.knowledge.store import documents as documents_repo

    served = await copy_freshness.served(org, namespace, sorted(set(keys)))
    states: dict[str, HeadState] = {}
    with own_write_reads():
        for part in ch_params.chunks(served):
            heads = await documents_repo.document_heads(org, namespace, part, deleted=True)
            states.update(
                (key, HeadState(head.version, head.content_sha256, head.deleted))
                for key, head in heads.items()
                if head.user_id == "-"
            )
    return states
