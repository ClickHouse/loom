"""A code host's items as Loom stores them, for a tracker binding on Loom's store.

Two repositories' issues and change requests, each a document of the `github` kind with its
host's id (`source_document_id`), in read namespace `a` (even numbers, `acme/widgets`) or
`b` (odd numbers, `acme/gadgets`), with the facets a binding maps to contract columns, and
the links a code host states between them:

- issues 1-40 and change requests 41-70; `state`, `label`, `severity`, `release`,
  `release_status` and `fix_version` on the issues, `state`, `merged_at` and `base_ref` on
  the change requests;
- strong `fixes` links from change request `n` to issue `n - 40` (41-60), a
  `duplicate_of` link from issue 3 to issue 1, a `backport_of` link from 63 to 43, and a
  lead `duplicate_of` link from issue 5 to issue 1, which is no edge;
- issue 9 moved: change request 49 fixes it at its earlier address, which an alias names
  (`moved_rows` builds the rows of another move);
- issue 11's text is hidden;
- issue 200 stored in a third read namespace `c`, which states it duplicates issue 2;
- issue 300 stored in `a`'s derived shadow under label set `SHADOW_SET`.

`rows` builds every row with the store's own builders; `load` inserts them, and the
`store_loom_corpus` fixture loads one for a fresh org of the integration suite. A fixed
time (`AT`) dates every row, so two loads are the same rows.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import pytest

from server.core import naming
from server.knowledge.domain.facets import FacetValue
from server.knowledge.domain.item_links import (
    AliasReason,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.store.document_facets import facet_row
from server.knowledge.store.item_links import alias_row, link_row

REPOS: Final = ("acme/widgets", "acme/gadgets")
ISSUES: Final = range(1, 41)
CHANGES: Final = range(41, 71)
# issue 9 moved from this number; change request 49 fixes it there
MOVED, MOVED_FROM, MOVED_FIX = 9, 109, 49
HIDDEN = 11
# the issue of a namespace not every reader reads, and the one it names as its duplicate
UNREAD, NAMES_UNREAD = 200, 2
# the issue of `a`'s derived shadow, and the label set it carries
DERIVED, SHADOW_SET = 300, 3
LEAD_FROM = 5
AT: Final = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
_WRITER: Final = Writer(actor="system:sync", source_class="external")


@dataclass(frozen=True)
class Corpus:
    """One org's corpus: its read namespaces and the canary text only `c`'s issue holds."""

    org: str
    a: str
    b: str
    c: str
    canary: str

    @property
    def read_namespaces(self) -> list[str]:
        return [self.a, self.b, self.c]

    @property
    def shadow(self) -> str:
        return naming.shadow_of(self.a)

    def namespace_of(self, n: int) -> str:
        if n == UNREAD:
            return self.c
        if n == DERIVED:
            return self.shadow
        return self.a if n % 2 == 0 else self.b


def repo_of(n: int) -> str:
    return REPOS[n % 2]


def is_change(n: int) -> bool:
    return n in CHANGES


def address(n: int) -> str:
    """Item `n`'s address, as the `github` kind writes it."""
    segment = "pull" if is_change(n) else "issues"
    return f"github://{repo_of(n)}/{segment}/{n}"


def ref(n: int) -> str:
    return f"{repo_of(n)}#{n}"


def host_id(n: int) -> str:
    return f"{'PR' if is_change(n) else 'I'}_{n}"


def title(n: int) -> str:
    return f"{'Change' if is_change(n) else 'Issue'} {n} of {repo_of(n)}"


def _document(corpus: Corpus, n: int) -> dict[str, Any]:
    kind = "pull" if is_change(n) else "issues"
    meta = {
        "source_document_id": host_id(n),
        "source_created_at": f"2026-10-{1 + n % 28:02d}T08:00:00Z",
        "source_author": f"user{n % 5}",
        "source_link": f"https://example.com/{repo_of(n)}/{kind}/{n}",
    }
    text = title(n) if n != UNREAD else f"{title(n)} {corpus.canary}"
    return {
        "org": corpus.org,
        "namespace": corpus.namespace_of(n),
        "source_uri": address(n),
        "title": f"#{n} {text}",
        "content": f"The body of {text}.",
        "metadata": json.dumps(meta),
        "tags": [],
        "version": 1,
        "superseded_at": None,
        "ingested_at": AT.replace(tzinfo=None),
        "hidden_json": '[{"s":0}]' if n == HIDDEN else "",
        "label_set_id": SHADOW_SET if n == DERIVED else 0,
    }


def _facets_of(n: int) -> Iterator[tuple[str, str]]:
    if is_change(n):
        merged = n % 2 == 0
        yield "state", "merged" if merged else "open"
        yield "base_ref", "main"
        if merged:
            yield "merged_at", "2026-10-20T00:00:00Z"
        return
    yield "state", "closed" if n % 3 == 0 else "open"
    yield "label", "crash" if n % 2 else "bug"
    yield "severity", "critical" if n % 5 == 0 else "low"
    if n % 4 == 0:
        yield "release", "1.1"
        yield "release_status", "Blockers"
        yield "fix_version", "1.1"


def _facet(corpus: Corpus, n: int, field: str, value: str, version: int) -> dict[str, Any]:
    item = ItemRef(corpus.org, corpus.namespace_of(n), address(n), 1)
    if field == "merged_at":
        typed = FacetValue(field, value, "datetime", time=AT.replace(tzinfo=None))
    else:
        typed = FacetValue(field, value, "keyword")
    return facet_row(item, _WRITER, typed, version=version)


def _link(
    corpus: Corpus,
    owner: int,
    relation: str,
    src: str,
    dst: str,
    version: int,
    authority: Authority = Authority.STRONG,
) -> dict[str, Any]:
    item = ItemRef(corpus.org, corpus.namespace_of(owner), address(owner), 1)
    stated = LinkAssertion(relation, src, dst, Basis.DECLARED, authority, "declared:host")
    return link_row(item, stated, _WRITER, asserted_at=AT.replace(tzinfo=None), version=version)


def numbers() -> list[int]:
    """Every item's number."""
    return [*ISSUES, *CHANGES, UNREAD, DERIVED]


def rows(corpus: Corpus) -> Mapping[str, Sequence[dict[str, Any]]]:
    """Every row of the corpus, by table."""
    docs = [_document(corpus, n) for n in numbers()]
    facets = [
        _facet(corpus, n, field, value, version)
        for version, (n, field, value) in enumerate(
            ((n, f, v) for n in numbers() for f, v in _facets_of(n)), start=1
        )
    ]
    stated: list[tuple[int, str, str, str, Authority]] = [
        (n, "fixes", address(n), address(n - 40), Authority.STRONG)
        for n in range(41, 61)
        if n != MOVED_FIX
    ]
    moved_from = f"github://{repo_of(MOVED)}/issues/{MOVED_FROM}"
    stated += [
        (MOVED_FIX, "fixes", address(MOVED_FIX), moved_from, Authority.STRONG),
        (3, "duplicate_of", address(3), address(1), Authority.STRONG),
        (63, "backport_of", address(63), address(43), Authority.STRONG),
        (LEAD_FROM, "duplicate_of", address(LEAD_FROM), address(1), Authority.LEAD),
        (UNREAD, "duplicate_of", address(UNREAD), address(NAMES_UNREAD), Authority.STRONG),
    ]
    links = [
        _link(corpus, owner, relation, src, dst, version, authority)
        for version, (owner, relation, src, dst, authority) in enumerate(stated, start=1)
    ]
    aliases = [
        alias_row(
            ItemRef(corpus.org, corpus.namespace_of(MOVED), address(MOVED), 1),
            _WRITER,
            alias_address=moved_from,
            canonical_address=address(MOVED),
            reason=AliasReason.MOVED,
            asserted_at=AT.replace(tzinfo=None),
            version=1,
        )
    ]
    return {
        "loom.documents": docs,
        "loom.document_facets": facets,
        "loom.item_links": links,
        "loom.address_aliases": aliases,
    }


def _aware(row: dict[str, Any]) -> list[Any]:
    """A row's values, each time aware: the client sends a naive one as its host's time."""
    return [
        v.replace(tzinfo=UTC) if isinstance(v, datetime) and v.tzinfo is None else v
        for v in row.values()
    ]


def moved_rows(corpus: Corpus, n: int, to: int) -> Mapping[str, Sequence[dict[str, Any]]]:
    """The rows of issue `n`'s move to number `to` in its own namespace and repository: the
    earlier address superseded, the item at the new one with the same host id, and a
    `moved` alias from the earlier address, by table."""
    at = AT.replace(tzinfo=None)
    earlier = {**_document(corpus, n), "version": 2, "superseded_at": at}
    moved = {**_document(corpus, n), "source_uri": address(to), "title": f"#{to} {title(n)}"}
    alias = alias_row(
        ItemRef(corpus.org, corpus.namespace_of(n), address(to), 1),
        _WRITER,
        alias_address=address(n),
        canonical_address=address(to),
        reason=AliasReason.MOVED,
        asserted_at=at,
        version=2,
    )
    return {"loom.documents": [earlier, moved], "loom.address_aliases": [alias]}


def insert(ch_client: Any, tables: Mapping[str, Sequence[dict[str, Any]]]) -> None:
    """Insert the rows of `tables` with a synchronous client, one insert per table."""
    for table, table_rows in tables.items():
        ch_client.insert(
            table,
            [_aware(r) for r in table_rows],
            column_names=list(table_rows[0]),
            settings={"optimize_on_insert": 0},
        )


def load(ch_client: Any, corpus: Corpus) -> None:
    """Insert every row of `corpus`."""
    insert(ch_client, rows(corpus))


@pytest.fixture
def store_loom_corpus(ch_client: Any) -> Corpus:
    """A fresh org's corpus, loaded through the integration suite's client; the suite's
    purge of the org removes it."""
    from tests.integration._resources import unique_org

    suffix = secrets.token_hex(3)
    corpus = Corpus(
        org=unique_org("tracker-loom"),
        a=f"items-{suffix}-a",
        b=f"items-{suffix}-b",
        c=f"items-{suffix}-c",
        canary=f"canary-{secrets.token_hex(6)}",
    )
    load(ch_client, corpus)
    return corpus


__all__ = [
    "AT",
    "CHANGES",
    "DERIVED",
    "HIDDEN",
    "ISSUES",
    "MOVED",
    "MOVED_FIX",
    "NAMES_UNREAD",
    "REPOS",
    "SHADOW_SET",
    "UNREAD",
    "Corpus",
    "address",
    "host_id",
    "insert",
    "load",
    "moved_rows",
    "numbers",
    "ref",
    "repo_of",
    "rows",
    "store_loom_corpus",
    "title",
]
