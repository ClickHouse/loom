"""What an erasure keeps for legal holds, as values: the held documents of its scope, and
the filter a document table's statements carry so they skip them.

A mutation binds no subquery, so the held documents reach a statement as bound lists of
hashes: a document by `cityHash64(namespace, source_uri)`, a row an item asserts (a link
or an alias) by its owner's `cityHash64(namespace, owner_uri)`, a chunk version by its
`version_id`, an original by `(namespace, sha)`. A filter is one of three modes:
`exclude` skips the held documents (a saga step whose held lists fit `HELD_PARAMS`
parameters, or a Postgres statement by address whatever their number, `by_address`),
`outside` skips every held namespace (the first run of a step whose held lists do not
fit), and `include` keeps to what it names: after the `outside` run a page of a user's
erasable originals of the held namespaces, with no document, or a page of a held
namespace's erasable documents; or the release runner's documents once their holds are
released. A filter by address, which a replay after a Postgres restore runs its document
steps under, says so (`by_address`): no step erases an original under it, and it names
no erasable original. One statement under it reaches into the held namespaces all the
same: the delete of a user's upload records, which keeps only those of the originals in
`held_blobs`. docs/architecture/legal-holds.md, "Erasures and legal holds", has the
design.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

HELD_PARAMS = 4  # not a setting: a mutation binds at most four 64 KiB lists of a kind
ERASABLE_PAGE = 10_000  # not a setting: addresses of one held-namespace page

# The wait scopes of a speaker erasure's held documents, in `loom.erasure_hold_waits` and in
# a content shard's `hold_waits`: the person's own document, whose release judges its head
# again; a derived document erased, or kept with its quoting revisions deleted; and an added
# document erased whole, or purged below its head.
SPEAKER_WAIT: Final = "speaker"
DERIVED_ERASE: Final = "speaker_derived"
DERIVED_SCRUB: Final = "speaker_derived_scrub"
ADDED_ERASE: Final = "speaker_added"
ADDED_BELOW: Final = "speaker_added_below"
SPEAKER_SCOPES: Final = frozenset(
    {SPEAKER_WAIT, DERIVED_ERASE, DERIVED_SCRUB, ADDED_ERASE, ADDED_BELOW}
)
# A derived wait row's revisions, in its `decision_keys`: the judged head of an erase, or
# the revisions a scrub deletes.
REVISION_KEY: Final = "revision:"

Kind = Literal["doc", "owner_doc", "version", "blob", "pending"]
Mode = Literal["exclude", "include", "outside"]

_DOC = "cityHash64(namespace, source_uri)"
# A link or alias row belongs to the item that asserts it.
_OWNER_DOC = "cityHash64(namespace, owner_uri)"
# Cuts a list into lists that each fit one bound parameter (`ch_params.chunks`).
Chunker = Callable[[Sequence[Any]], Iterable[Sequence[Any]]]


def named_revisions(row: Mapping[str, Any]) -> list[int]:
    """The revisions the derived wait row `row` names (`REVISION_KEY`)."""
    return [
        int(str(k).removeprefix(REVISION_KEY))
        for k in row.get("decision_keys") or ()
        if str(k).startswith(REVISION_KEY)
    ]


class FilterOverflow(Exception):
    """A document list needs more than HELD_PARAMS parameters of a kind: the caller
    halves it and builds a filter for each half."""


def _fitting[T](chunk: Chunker, values: Sequence[T]) -> tuple[tuple[T, ...], ...] | None:
    """`values` cut into bound parameters; None past HELD_PARAMS of them."""
    parts = tuple(tuple(p) for p in chunk(list(values)))
    return parts if len(parts) <= HELD_PARAMS else None


def _ors(terms: Sequence[str]) -> str:
    """` AND (a OR b ...)`, or ` AND 0` with no term: an include filter keeps to what it
    names, and an empty one names nothing."""
    return f" AND ({' OR '.join(terms)})" if terms else " AND 0"


@dataclass(frozen=True, slots=True)
class DocFilter:
    """What a document table's statements skip (`exclude`), keep to (`include`) or leave
    out by namespace (`outside`), but for the delete of a user's upload records under a
    filter by address, which keeps only those of the originals in `held_blobs`."""

    mode: Mode
    doc_keys: tuple[tuple[int, ...], ...] = ()  # chunks of cityHash64(namespace, source_uri)
    # Chunks of loom.chunk_terms version ids, sipHash64(namespace, source_uri, doc_version).
    version_ids: tuple[tuple[int, ...], ...] = ()
    # Chunks of (namespace, sha): under `exclude` the erasable originals of held
    # namespaces, under `include` exactly the filter's originals: its documents', or with
    # no document a page of a user's erasable originals. The filter of a user's release
    # runner holds each original its documents name but those a document still held,
    # another document of the user's or a write of the user's not yet stored as a
    # document version names (`steps_held._filter_of`, `steps_held.release_keys`).
    blobs: tuple[tuple[tuple[str, str], ...], ...] = ()
    # (namespace, source_uri): Postgres, bucket keys and anchor cursors; every include
    # filter carries its documents.
    docs: tuple[tuple[str, str], ...] = ()
    namespaces: tuple[str, ...] = ()  # exclude and outside: the held namespaces
    # (namespace, sha) of the originals the held documents name that an upload record of
    # the erased user names (`HeldScope.held_uploads`): Postgres alone, where a replay's
    # delete of the user's upload records keeps those of them. The filter by address sets
    # it, and no other: it names no erasable original, so one built without the list
    # keeps no upload record. A run beside a hold needs none: under `exclude` its delete
    # takes, in a held namespace, the records of the erasable originals alone, and under
    # `outside` it leaves the held namespaces' records to the pages of originals. It is
    # not cut to fit as the lists above are: the statement binds it whole with every page
    # of its delete, and Postgres anti-joins the user's records with it. It holds at most
    # one pair per upload record of the user in the held namespaces. A list the store
    # refuses, as one past what a message carries, fails the step with no record deleted.
    held_blobs: tuple[tuple[str, str], ...] = ()
    # The filter by address (`HeldScope.by_address`): a replay after a Postgres restore
    # runs its Postgres document steps under it, and a name rewrite its Postgres
    # statements. It holds no key, chunk version or erasable original for a ClickHouse
    # statement, and after a restore ClickHouse holds what was written after the erasure:
    # a step erases no original under it.
    by_address: bool = False
    # `blobs` as one set: a bucket listing asks `keeps_object` once per key.
    _blob_set: frozenset[tuple[str, str]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_blob_set", frozenset(b for part in self.blobs for b in part))

    def predicate(self, kind: Kind, *, sha: str = "toString(sha256)") -> tuple[str, dict[str, Any]]:
        """The fragment (leading ` AND`) and its parameters for a table of `kind`. `sha`
        names an original's hash in the statement (`blob` only): a read over a union that
        aliases the column passes the alias."""
        params: dict[str, Any] = {}
        if kind == "pending":
            return (" AND 0", params) if self.mode == "include" else ("", params)
        if self.mode == "outside":
            params["f_ns"] = list(self.namespaces)
            return " AND namespace NOT IN {f_ns:Array(String)}", params
        lists, column, typ = {
            "doc": (self.doc_keys, _DOC, "Array(UInt64)"),
            "owner_doc": (self.doc_keys, _OWNER_DOC, "Array(UInt64)"),
            "version": (self.version_ids, "version_id", "Array(UInt64)"),
            "blob": (self.blobs, f"(namespace, {sha})", "Array(Tuple(String, String))"),
        }[kind]
        prefix = {"doc": "f_d", "owner_doc": "f_o", "version": "f_v", "blob": "f_b"}[kind]
        names = [f"{prefix}{i}" for i in range(len(lists))]
        params.update({n: list(part) for n, part in zip(names, lists, strict=True)})
        if self.mode == "include":
            return _ors([f"{column} IN {{{n}:{typ}}}" for n in names]), params
        if kind == "blob":
            # Outside the held namespaces every original goes; inside, the erasable ones.
            params["f_ns"] = list(self.namespaces)
            inside = [f"{column} IN {{{n}:{typ}}}" for n in names]
            return (
                f" AND (namespace NOT IN {{f_ns:Array(String)}}"
                f"{''.join(' OR ' + t for t in inside)})",
                params,
            )
        return "".join(f" AND {column} NOT IN {{{n}:{typ}}}" for n in names), params

    def keeps_object(self, namespace: str, sha: str) -> bool:
        """Whether a bucket object of the original (namespace, sha) stays."""
        if self.mode == "outside":
            return namespace in self.namespaces
        named = (namespace, sha) in self._blob_set
        if self.mode == "include":
            return not named
        return namespace in self.namespaces and not named


@dataclass(frozen=True, slots=True)
class HeldScope:
    """The held documents of an erasure's scope, read once per step."""

    # Namespaces of the scope with an active hold, and in a replay after a ClickHouse
    # restore those of the heads its erasure covered (`steps_held.covered_heads`).
    namespaces: tuple[str, ...]
    # (copy, namespace) of each mirror or derived shadow of `namespaces`, which its
    # namespace's holds keep
    mirrors: tuple[tuple[str, str], ...] = ()
    # (namespace, source_uri, source_name) of the held documents of the scope: those with
    # a row in it, and for a user's scope also those that name an original of the user's
    # upload records that the erasure keeps, whoever wrote them.
    docs: tuple[tuple[str, str, str], ...] = ()
    doc_keys: tuple[int, ...] = ()  # cityHash64(namespace, source_uri) of `docs`, read with them
    version_ids: tuple[int, ...] = ()  # chunk versions of the held documents
    # Of the originals the held documents name, in a stored version, at a head not yet
    # published or in a version stored or not yet settled at such a head's address,
    # those an upload record of the erased user names, under the Postgres
    # authority: the list a replay's delete of the user's upload records binds
    # (`by_address`). Empty for a namespace's scope and under the ClickHouse authority.
    held_uploads: tuple[tuple[str, str], ...] = ()
    # The only originals of a held namespace the erasure deletes. A namespace's scope:
    # those an erasable head names and no held head does. A user's: the user's own that
    # no stored version of a held document names, whether a head names them or not.
    # Neither holds an original a held head not yet published names, one a delivery not
    # yet settled at such a head's address names, or one a version stored there names:
    # for a user any stored version, for a namespace the stored head.
    erasable_blobs: tuple[tuple[str, str], ...] = ()
    _erasable_set: frozenset[tuple[str, str]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_erasable_set", frozenset(self.erasable_blobs))

    def empty(self) -> bool:
        return not self.namespaces

    def keeps_object(self, namespace: str, sha: str) -> bool:
        """Whether the erasure keeps a bucket object of the original (namespace, sha):
        in a held namespace, every original but the erasable ones."""
        return namespace in self.namespaces and (namespace, sha) not in self._erasable_set

    def exclusion(self, chunk: Chunker) -> DocFilter | None:
        """The `exclude` filter of the held documents, each list cut into bound parameters
        by `chunk` (`ch_params.chunks`); None when a list needs more than HELD_PARAMS of
        them (about 10,000 held documents or 2,800 erasable originals, which for a user
        are their own in the held namespaces that no held version names): the step then
        runs `outside` and a page at a time."""
        keys = _fitting(chunk, sorted(set(self.doc_keys)))
        versions = _fitting(chunk, sorted(set(self.version_ids)))
        blobs = _fitting(chunk, sorted(set(self.erasable_blobs)))
        if keys is None or versions is None or blobs is None:
            return None
        return DocFilter(
            mode="exclude",
            doc_keys=keys,
            version_ids=versions,
            blobs=blobs,
            docs=tuple((ns, uri) for ns, uri, _ in self.docs),
            namespaces=self.namespaces,
        )

    def by_address(self, kept: Collection[tuple[str, str]]) -> DocFilter:
        """The `exclude` filter, by address alone, of the held documents at the
        addresses `kept` (the ones an erasure waits on and, for a name rewrite, the ones
        ClickHouse still names the user on), however many they are, for a
        Postgres statement: it binds the addresses as two arrays of any length. The
        filter holds no key, chunk version or erasable original, so a ClickHouse
        statement on documents takes no predicate from it, and one on originals leaves
        out the held namespaces: the read of a scope's document ids under it leaves its
        addresses out itself (`steps_pg.documents_in_clickhouse`). It carries the held
        originals the user's upload records name, read with the held scope, so the
        delete of a user's upload records under it keeps those of every held original,
        of a document kept by address or not, and takes every other. It is marked
        `by_address`: a user's catalog step under it erases no original."""
        return DocFilter(
            mode="exclude",
            docs=tuple((ns, uri) for ns, uri, _ in self.docs if (ns, uri) in kept),
            namespaces=self.namespaces,
            held_blobs=self.held_uploads,
            by_address=True,
        )

    def outside(self) -> DocFilter:
        return DocFilter(mode="outside", namespaces=self.namespaces)


def include(
    chunk: Chunker,
    docs: Sequence[tuple[str, str]],
    doc_keys: Sequence[int],
    version_ids: Sequence[int],
    blobs: Sequence[tuple[str, str]],
) -> DocFilter | None:
    """The `include` filter of exactly `docs`, with their keys, chunk versions and the
    originals the caller found erasable for them (`steps_held._filter_of`), or with no
    document a page of a user's erasable originals; None when a list needs more than
    HELD_PARAMS parameters."""
    keys = _fitting(chunk, sorted(set(doc_keys)))
    versions = _fitting(chunk, sorted(set(version_ids)))
    parts = _fitting(chunk, sorted(set(blobs)))
    if keys is None or versions is None or parts is None:
        return None
    return DocFilter(
        mode="include", doc_keys=keys, version_ids=versions, blobs=parts, docs=tuple(docs)
    )
