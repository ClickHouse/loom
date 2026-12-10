"""`head_states`: the heads of a namespace's shared documents by address, for a reader
that holds a stored reference to a document.

A deleted head is returned and marked. An address with no row, one whose head belongs to
one user and a withheld copy of an assigned source are all absent. The addresses are
read where their last write is, one statement for each list a parameter carries, and a
statement that fails fails the read.
"""

from __future__ import annotations

import functools
from typing import Any

import pytest

from server.core import ch_params
from server.core.ch import sequential_reads_var
from server.knowledge.app import copy_freshness, document_state
from server.knowledge.app.document_state import HeadState
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentHead

ORG, NS = "acme", "team"
SHA = "a" * 64
HELD = {
    "kb/live.md": DocumentHead(20, SHA, "-", False),
    "kb/deleted.md": DocumentHead(30, SHA, "-", True),
    "kb/unhashed.md": DocumentHead(40, "", "-", False),
    # One user's document under an address a shared reference names.
    "kb/personal.md": DocumentHead(50, SHA, "u-7", False),
    "kb/withheld.md": DocumentHead(60, SHA, "-", False),
}


class _Store:
    """The store's head read over `HELD`: the lists it was asked, and how."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, fail_on: int = 0) -> None:
        self.asked: list[list[str]] = []
        self.fail_on = fail_on
        monkeypatch.setattr(documents_repo, "document_heads", self.document_heads)
        monkeypatch.setattr(copy_freshness, "served", self.served)

    async def served(self, org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        assert (org, namespace) == (ORG, NS)
        return [uri for uri in uris if uri != "kb/withheld.md"]

    async def document_heads(
        self, org: str, namespace: str, uris: list[str], *, deleted: bool = False, **_: Any
    ) -> dict[str, DocumentHead]:
        # Deleted heads are asked for, where the document's last write is.
        assert (org, namespace, deleted) == (ORG, NS, True)
        assert sequential_reads_var.get() is True
        self.asked.append(list(uris))
        if len(self.asked) == self.fail_on:
            raise ConnectionError("the store did not answer")
        return {uri: HELD[uri] for uri in uris if uri in HELD}


async def test_only_shared_heads_are_returned_and_a_deleted_one_is_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when one user's document, a withheld copy or an address with no row is
    returned, when a deleted head is dropped or unmarked, or when an address is read
    twice."""
    store = _Store(monkeypatch)
    keys = [*HELD, "kb/absent.md", "kb/live.md"]
    assert await document_state.head_states(ORG, NS, keys) == {
        "kb/live.md": HeadState(20, SHA, False),
        "kb/deleted.md": HeadState(30, SHA, True),
        "kb/unhashed.md": HeadState(40, "", False),
    }
    # One statement, of the distinct addresses a read serves.
    (asked,) = store.asked
    assert asked == sorted({*HELD, "kb/absent.md"} - {"kb/withheld.md"})
    assert sequential_reads_var.get() is False


async def test_the_addresses_are_read_in_lists_and_a_failed_list_fails_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when addresses past one parameter's size are sent in one statement, when
    the lists are not read one after the other, or when a statement that fails
    answers the heads the earlier lists read. No address asks nothing."""
    monkeypatch.setattr(
        document_state.ch_params, "chunks", functools.partial(ch_params.chunks, limit=40)
    )
    store = _Store(monkeypatch)
    found = await document_state.head_states(ORG, NS, list(HELD))
    assert len(store.asked) > 1 and sorted(found) == [
        "kb/deleted.md",
        "kb/live.md",
        "kb/unhashed.md",
    ]
    assert [uri for part in store.asked for uri in part] == sorted(set(HELD) - {"kb/withheld.md"})

    failing = _Store(monkeypatch, fail_on=2)
    with pytest.raises(ConnectionError):
        await document_state.head_states(ORG, NS, list(HELD))
    assert len(failing.asked) == 2

    empty = _Store(monkeypatch)
    assert await document_state.head_states(ORG, NS, []) == {}
    assert empty.asked == []
