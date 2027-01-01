"""The mark tables: `loom.document_open_marks` (the open mark of each section and cause
now), `loom.document_marks` (every version of every episode: history) and
`loom.document_mark_events` (a repository entering or leaving an episode, a part closed).

This module builds their rows and holds their statements. `mark_writes.write_wave` is
the one caller of the inserts, so every mark version lands in one wave under the claims
of its documents. An episode version of a document stored in a derived shadow carries the
label set and removals of the document version it describes, withheld from every reader
when it holds another version's text (`DocRow`). A history reads the episodes under the
reader's label condition (`history_reads`), and every read of a shadow's open marks, a
page's, a stale list's or its filter's, reads an open row only when its episode is one
that condition admits (`served_open_rows`): one shadow address holds in turn the
documents of label sets a reader may not read. A write plans over every open mark of its
documents and reads with them whether that condition admits each (`held_marks`), so its
reply names only those. The erasure statements live in
`server/erasure/store/steps_living_documents.py`.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any, Final, NamedTuple, TypedDict, cast

from server.code.domain.index.repo_documents import address_prefix
from server.core import label_scope, naming, request_work
from server.core.background import gather_or_cancel
from server.core.ch import decision_reads, sequential_reads
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain import marks
from server.knowledge.domain.marks import BodyMarks, EpisodeKey, Mark, Part
from server.knowledge.store.documents import (
    excluded_sql,
    judged_and,
    outranked_and,
    prefixes_sql,
)

EPISODES = "loom.document_marks"
OPEN = "loom.document_open_marks"
EVENTS = "loom.document_mark_events"
OPEN_KEY = ("org", "namespace", "source_uri", "section_key", "cause")
# not a setting: bounds one read; a document holds at most a few open marks a section
_OPEN_PER_DOCUMENT = 512
# a prefix of the episode key: one document's episodes
_DOCUMENT_EPISODES = (
    f"SELECT * FROM {EPISODES} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
    " AND source_uri = {uri:String}"
)
_OPEN_READ_MAX = 10_000  # not a setting: the open marks of one page of hits
NAMESPACES_PAGE = 1_000  # not a setting: namespaces one candidate read pages
_REPO_OPEN_PAGE = 10_000  # not a setting: documents one page of a repository's open marks names
# What the flag precision counts a repository's closed parts by.
_PRECISION_KINDS: Final = (
    "channel",
    "state",
    "change_kind",
    "def_kind",
    "how",
    "closer",
    "format_only",
)
# ' AND …' over the events: the code mark events of the repository `repo` from `first` to
# `last` (UTC days), a key range of the events' sort key.
_REPO_CODE_DAYS: Final = (
    " AND repo_id = {repo:String} AND day >= {first:Date} AND day <= {last:Date} AND cause = 'code'"
)


class DocIdentity(NamedTuple):
    """The document's identity beyond its address: every mark row carries it."""

    agent: str
    user_id: str
    session_id: str


class _MarkCols(TypedDict):
    org: str
    namespace: str
    source_uri: str
    section_key: str
    cause: str
    mark_id: str
    agent: str
    user_id: str
    session_id: str
    actor: str
    section_path: list[str]
    repo_ids: list[str]
    code_namespaces: list[str]
    worst_state: str
    demotes: int
    sorts_last: int
    first_commit: str
    latest_commit: str
    latest_commit_author: str
    section_sha256: str
    parts: str
    opened_at: datetime
    changed_at: datetime
    version: int


class MarkRow(_MarkCols):
    """A row of `loom.document_marks`, with the label set and removals of the document
    version it describes and whether it is withheld from every reader: a target
    document's 0, [] and 0."""

    open: int
    closed_at: datetime | None
    closed_how: str
    closed_by: str
    closed_channel: str
    label_set_id: int
    reach_removed: list[str]
    withheld: int


class OpenMarkRow(_MarkCols):
    """A row of `loom.document_open_marks`."""

    returned_only: int
    oldest_alarm_at: datetime | None
    tombstoned_at: datetime | None


class EventRow(TypedDict):
    """A row of `loom.document_mark_events`."""

    org: str
    repo_id: str
    day: date
    namespace: str
    source_uri: str
    mark_id: str
    agent: str
    user_id: str
    session_id: str
    actor: str
    at: datetime
    cause: str
    event: str
    code_namespace: str
    opened_at: datetime
    channel: str
    kind: str
    def_kind: str
    state: str
    change_kind: str
    how: str
    closer: str
    format_only: int


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo is not None else at


class EpisodeLabel(NamedTuple):
    """The label columns of an episode version: the label set and removals of the document
    version it describes, and whether no reader is served it."""

    label: label_scope.RowLabel
    withheld: bool


# A target document's episode version: no label, served to every reader of the target.
UNLABELLED: Final = EpisodeLabel((0, ()), withheld=False)


def episode_keys(org: str, held: Sequence[Mark]) -> list[EpisodeKey]:
    """The episode key of each of `held`, as `episode_labels` reads them."""
    return [(org, m.namespace, m.source_uri, m.cause, m.mark_id) for m in held]


def foreign_marks(
    org: str,
    head: label_scope.RowLabel,
    held: Sequence[Mark],
    labels: Mapping[EpisodeKey, EpisodeLabel],
) -> frozenset[str]:
    """The ids of `held`, open marks of a document stored in a derived shadow whose head
    carries `head`, whose episode that head does not serve: its newest stored version
    (`labels`, as `episode_labels` reads them) is withheld or carries another label, or no
    version is stored. Such an episode describes a version the head's readers may not
    read: carried from the document the head was written over, of a label an erasure
    took, or with its stored versions erased."""
    own = EpisodeLabel(head, withheld=False)
    return frozenset(
        m.mark_id
        for m, k in zip(held, episode_keys(org, held), strict=True)
        if labels.get(k) != own
    )


class DocRow(NamedTuple):
    """What a mark row carries beyond the mark: its document's org and identity, who
    wrote the version, the options its flags follow and its version, and for an episode
    version its label columns (those of a document stored in a derived shadow; none for a
    target's)."""

    org: str
    identity: DocIdentity
    actor: str
    body_marks: BodyMarks
    version: int
    label: EpisodeLabel = UNLABELLED


def _cols(mark: Mark, w: DocRow) -> _MarkCols:
    return _MarkCols(
        org=w.org,
        namespace=mark.namespace,
        source_uri=mark.source_uri,
        section_key=mark.section_key,
        cause=mark.cause,
        mark_id=mark.mark_id,
        agent=w.identity.agent,
        user_id=w.identity.user_id,
        session_id=w.identity.session_id,
        actor=w.actor,
        section_path=list(mark.section_path),
        repo_ids=list(mark.repo_ids),
        code_namespaces=list(mark.code_namespaces),
        worst_state=marks.worst_state(mark),
        demotes=int(marks.demotes(mark, body_marks=w.body_marks)),
        sorts_last=int(marks.sorts_last(mark, body_marks=w.body_marks)),
        first_commit=mark.first_commit,
        latest_commit=mark.latest_commit,
        latest_commit_author=mark.latest_commit_author,
        section_sha256=mark.section_sha256,
        parts=marks.encode_parts(mark.parts),
        opened_at=_naive(mark.opened_at),
        changed_at=_naive(mark.changed_at),
        version=w.version,
    )


def mark_row(mark: Mark, w: DocRow) -> MarkRow:
    """One episode version of `mark`, with `w`'s label columns."""
    return MarkRow(
        **_cols(mark, w),
        open=int(mark.open),
        closed_at=_naive(mark.closed_at) if mark.closed_at is not None else None,
        closed_how=mark.closed_how,
        closed_by=mark.closed_by,
        closed_channel=mark.closed_channel,
        label_set_id=w.label.label[0],
        reach_removed=list(w.label.label[1]),
        withheld=int(w.label.withheld),
    )


def open_row(mark: Mark, w: DocRow, *, tombstoned_at: datetime | None = None) -> OpenMarkRow:
    """The open state of `mark`'s section and cause; a closed mark (or an explicit
    `tombstoned_at`: a relocated mark's old key) writes the tombstone version."""
    gone = tombstoned_at or (mark.closed_at if not mark.open else None)
    return OpenMarkRow(
        **_cols(mark, w),
        returned_only=int(marks.returned_only(mark)),
        oldest_alarm_at=marks.oldest_alarm_at(mark),
        tombstoned_at=_naive(gone) if gone is not None else None,
    )


def _part_id(p: Part) -> tuple[str, str]:
    return (p["key"], p["opened_at"])


def _repos(mark: Mark) -> dict[str, str]:
    """repo_id -> code namespace of the repositories a mark's events name: those of its
    open parts, and '' alone for a source or decision mark, which names none."""
    if mark.cause != "code":
        return {"": ""}
    return dict(zip(mark.repo_ids, mark.code_namespaces, strict=True))


def event_rows(
    before: Mark | None, after: Mark, *, org: str, identity: DocIdentity, actor: str
) -> list[EventRow]:
    """`opened` for each repository that entered the open repositories (every one when
    the episode is new; '' for a source mark), one `part_closed` per part this version
    closed, `closed` for each repository that left them (every remaining one when the
    episode closed)."""
    at = _naive(after.changed_at)
    was = before if before is not None and before.open and before.mark_id == after.mark_id else None
    open_before = _repos(was) if was is not None else {}
    open_after = _repos(after) if after.open else {}

    def row(event: str, repo: str, cns: str, opened: datetime, **part: Any) -> EventRow:
        base: dict[str, Any] = {
            "channel": "",
            "kind": "",
            "def_kind": "",
            "state": "",
            "change_kind": "",
            "how": "",
            "closer": "",
            "format_only": 0,
        }
        return cast(
            EventRow,
            {
                "org": org,
                "repo_id": repo,
                "day": at.date(),
                "namespace": after.namespace,
                "source_uri": after.source_uri,
                "mark_id": after.mark_id,
                "agent": identity.agent,
                "user_id": identity.user_id,
                "session_id": identity.session_id,
                "actor": actor,
                "at": at,
                "cause": after.cause,
                "event": event,
                "code_namespace": cns,
                "opened_at": opened,
                **base,
                **part,
            },
        )

    out = [
        row("opened", r, c, _naive(after.opened_at))
        for r, c in sorted(open_after.items())
        if r not in open_before
    ]
    still = {_part_id(p) for p in (was.parts if was is not None else ()) if p["closed_at"] is None}
    for p in after.parts:
        if p["closed_at"] is not None and _part_id(p) in still:
            out.append(
                row(
                    "part_closed",
                    p["repo_id"],
                    p["code_namespace"],
                    marks.parsed_at(p["opened_at"]),
                    channel=p["channel"],
                    kind=p["kind"],
                    def_kind=p["def_kind"],
                    state=p["state"],
                    change_kind=p["change_kind"],
                    how=p["how"],
                    closer=marks.closer_of(p["by"], p["by_channel"]),
                    format_only=int(p["format_only"]),
                )
            )
    out += [
        row("closed", r, c, _naive(after.opened_at))
        for r, c in sorted(open_before.items())
        if r not in open_after
    ]
    return out


def mark_of(row: Mapping[str, Any]) -> Mark:
    """The mark a row of either table holds."""
    is_open = bool(row["open"]) if "open" in row else row.get("tombstoned_at") is None
    return Mark(
        mark_id=str(row["mark_id"]),
        namespace=str(row["namespace"]),
        source_uri=str(row["source_uri"]),
        section_key=str(row["section_key"]),
        section_path=tuple(row["section_path"]),
        cause=row["cause"],
        repo_ids=tuple(row["repo_ids"]),
        code_namespaces=tuple(row["code_namespaces"]),
        open=is_open,
        parts=marks.decode_parts(str(row["parts"])),
        first_commit=str(row["first_commit"]),
        latest_commit=str(row["latest_commit"]),
        latest_commit_author=str(row["latest_commit_author"]),
        section_sha256=str(row["section_sha256"]),
        opened_at=row["opened_at"],
        changed_at=row["changed_at"],
        closed_at=row.get("closed_at"),
        closed_how=str(row.get("closed_how") or ""),
        closed_by=str(row.get("closed_by") or ""),
        closed_channel=str(row.get("closed_channel") or ""),
        version=int(row["version"]),
    )


def identity_of(row: Mapping[str, Any]) -> DocIdentity:
    return DocIdentity(str(row["agent"]), str(row["user_id"]), str(row["session_id"]))


async def open_rows_of_documents(
    org: str,
    docs: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
    scope: label_scope.LabelScope | None = None,
) -> list[OpenMarkRow]:
    """The open rows of `docs`: point ranges of the open table's key, which holds only
    open marks and young tombstones, the documents bound a slice at a time. With `scope`,
    when a derived shadow is among them, each row also carries `served`, whether `scope`
    admits its episode (`served_open_term`), selected in the same statement."""
    wanted = sorted(set(docs))
    params: dict[str, Any] = {"org": org, "docs": wanted, "limit": _OPEN_PER_DOCUMENT * len(wanted)}
    served = ""
    shadows = sorted({ns for ns, _ in wanted if naming.is_shadow(ns)})
    if scope is not None and shadows:
        within = "(namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
        served = (
            f", {served_open_term(scope, shadows, params, prefix='so', within=within)} AS served"
        )
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT *{served} FROM {OPEN} FINAL WHERE org = {{org:String}}"
        " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
        " AND tombstoned_at IS NULL LIMIT {limit:UInt32}",
        params,
        "docs",
    )
    return [cast(OpenMarkRow, r) for r in rows]


async def open_of_documents(
    org: str, docs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], list[Mark]]:
    """(namespace, source_uri) -> the open marks of each of `docs`."""
    out: dict[tuple[str, str], list[Mark]] = defaultdict(list)
    for r in await open_rows_of_documents(org, docs, ch=ch):
        out[(r["namespace"], r["source_uri"])].append(mark_of(r))
    return dict(out)


class HeldMarks(NamedTuple):
    """Every open mark of some documents, and those of them a request is not served."""

    marks: dict[tuple[str, str], list[Mark]]  # (namespace, source_uri) -> its open marks
    unserved: frozenset[tuple[str, str, str]]  # (namespace, source_uri, mark_id)


async def held_marks(
    org: str,
    docs: Sequence[tuple[str, str]],
    scope: label_scope.LabelScope,
    *,
    ch: _CHClient | None = None,
) -> HeldMarks:
    """Every open mark of `docs`, as `open_of_documents` reads them, with those of a
    derived shadow whose episode `scope` does not admit (`served_open_term`), judged in
    the same statement: what a write plans over, and what its reply leaves out."""
    marks: dict[tuple[str, str], list[Mark]] = defaultdict(list)
    unserved: set[tuple[str, str, str]] = set()
    for r in await open_rows_of_documents(org, docs, ch=ch, scope=scope):
        key = (str(r["namespace"]), str(r["source_uri"]))
        marks[key].append(mark_of(r))
        if not cast(Mapping[str, Any], r).get("served", 1):
            unserved.add((*key, str(r["mark_id"])))
    return HeldMarks(dict(marks), frozenset(unserved))


async def open_key_versions(
    org: str, keys: Sequence[tuple[str, ...]], *, ch: _CHClient | None = None
) -> dict[tuple[str, ...], int]:
    """(namespace, source_uri, section_key, cause) -> the newest version of each of `keys`
    in the open table, tombstones included; a key with no row is absent. Point ranges of
    the open table's key, the keys bound a slice at a time."""
    wanted = sorted(set(keys))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT namespace, source_uri, section_key, cause, max(version) AS version FROM {OPEN}"
        " WHERE org = {org:String} AND (namespace, source_uri, section_key, cause)"
        " IN {keys:Array(Tuple(String, String, String, String))}"
        " GROUP BY namespace, source_uri, section_key, cause LIMIT {n:UInt32}",
        {"org": org, "keys": wanted, "n": len(wanted)},
        "keys",
    )
    return {tuple(str(r[c]) for c in OPEN_KEY[1:]): int(r["version"]) for r in rows}


async def episode_labels(
    keys: Sequence[EpisodeKey], *, ch: _CHClient | None = None
) -> dict[EpisodeKey, EpisodeLabel]:
    """The label columns of the newest stored version of each episode of `keys`; an
    episode with no stored version is absent. Point ranges of the whole episode key, one
    statement for each org, the keys bound a slice at a time. A decision statement read
    sequentially consistent: the label decides who reads the episode version written next
    (`mark_writes.write_wave`), and a replica behind the newest version reads none or an
    older label."""
    by_org: dict[str, list[tuple[str, ...]]] = defaultdict(list)
    for k in sorted(set(keys)):
        by_org[k[0]].append(k[1:])
    out: dict[EpisodeKey, EpisodeLabel] = {}
    with decision_reads(), sequential_reads():
        for org, wanted in by_org.items():
            rows = await query_all_sliced(
                ch or _default_client(),
                "SELECT namespace, source_uri, cause, mark_id,"
                " argMax((label_set_id, reach_removed, withheld), version) AS label"
                f" FROM {EPISODES} WHERE org = {{org:String}}"
                " AND (namespace, source_uri, cause, mark_id)"
                " IN {keys:Array(Tuple(String, String, String, UUID))}"
                " GROUP BY namespace, source_uri, cause, mark_id LIMIT {n:UInt32}",
                {"org": org, "keys": wanted, "n": len(wanted)},
                "keys",
            )
            for r in rows:
                key = (org, str(r["namespace"]), str(r["source_uri"]), str(r["cause"]))
                set_id, removed, withheld = r["label"]
                out[(*key, str(r["mark_id"]))] = EpisodeLabel(
                    (int(set_id), tuple(removed)), withheld=bool(withheld)
                )
    return out


async def decision_episodes(
    org: str,
    docs: Sequence[tuple[str, str]],
    *,
    needles: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], list[MarkRow]]:
    """(namespace, source_uri) -> every `decision` episode of each of `docs`, with
    `needles` only those whose `parts` hold one (as `pages_naming` takes them): point
    ranges of the episodes' key prefix (org, namespace, source_uri, cause), the documents
    bound a slice at a time. No cap: a settle scrubs every episode naming a decision that
    holds no row, and only the rare pages of an erasure or a purge are read."""
    wanted = sorted(set(docs))
    params: dict[str, Any] = {"org": org, "docs": wanted}
    named = ""
    if needles:
        params["needles"] = list(needles)
        named = " AND arrayExists(n -> position(parts, n) > 0, {needles:Array(String)})"
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT * FROM {EPISODES} FINAL WHERE org = {{org:String}}"
        " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
        f" AND cause = 'decision'{named}",
        params,
        "docs",
    )
    out: dict[tuple[str, str], list[MarkRow]] = defaultdict(list)
    for r in rows:
        out[(str(r["namespace"]), str(r["source_uri"]))].append(cast(MarkRow, r))
    return dict(out)


async def decision_open_rows(
    org: str, docs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[OpenMarkRow]:
    """Every `decision` row of the open table for `docs`, a tombstoned one included (a
    mark closed within TOMBSTONE_DAYS keeps its parts there until the purge), the
    documents bound a slice at a time. `cause` is the last sort-key column, so the read is
    point ranges of the document prefix filtered by cause."""
    wanted = sorted(set(docs))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT * FROM {OPEN} FINAL WHERE org = {{org:String}}"
        " AND (namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
        " AND cause = 'decision' LIMIT {limit:UInt32}",
        {"org": org, "docs": wanted, "limit": _OPEN_PER_DOCUMENT * len(wanted)},
        "docs",
    )
    return [cast(OpenMarkRow, r) for r in rows]


# The documents whose `decision` rows of one mark table hold one of the needles in their
# parts. `org` and `cause` are sort-key columns of both tables, so the PREWHERE skips the
# org's other marks.
_PAGES_NAMING_SQL = """
SELECT DISTINCT namespace, source_uri FROM {table}
PREWHERE org = {{org:String}} AND cause = 'decision'
WHERE arrayExists(n -> position(parts, n) > 0, {{needles:Array(String)}})
LIMIT {{limit:UInt32}}"""


async def pages_naming(
    org: str,
    needles: Sequence[str],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """(namespace, source_uri) of every document with a `decision` row in either mark
    table, any version, whose `parts` holds one of `needles` (each the quoted string
    `marks.encode_parts` writes for an address, so `ns/decision:ab` never matches
    `ns/decision:abc`), sorted, at most `limit`. No FINAL: an older version only adds a
    page the settle then finds clean."""
    if not needles:
        return []
    client = ch or _default_client()
    params = {"org": org, "needles": list(needles), "limit": limit}
    found: set[tuple[str, str]] = set()
    for table in (OPEN, EPISODES):
        rows = await client.query_all(_PAGES_NAMING_SQL.format(table=table), params)
        found |= {(str(r["namespace"]), str(r["source_uri"])) for r in rows}
    return sorted(found)[:limit]


class MarkParts(NamedTuple):
    """The parts of one mark row's newest version, with its document."""

    namespace: str
    source_uri: str
    parts: str


# The newest version of every `decision` row of one mark table outside the namespaces
# {ns}, open or closed, whose parts hold one of the needles. FINAL with an explicit
# PREWHERE on two sort-key columns, which every version of a row shares; the parts test
# reads the version FINAL keeps.
_ROWS_NAMING_SQL = """
SELECT namespace, source_uri, parts FROM {table} FINAL
PREWHERE org = {{org:String}} AND cause = 'decision'
WHERE NOT (namespace IN {{ns:Array(String)}})
  AND arrayExists(n -> position(parts, n) > 0, {{needles:Array(String)}})"""


async def decision_rows_naming(
    org: str, needles: Sequence[str], *, outside: Sequence[str], ch: _CHClient | None = None
) -> list[MarkParts]:
    """(namespace, source_uri, parts) of the newest version of every `decision` row of
    either mark table, open or closed, outside the namespaces `outside`, whose `parts`
    holds one of `needles`."""
    if not needles:
        return []
    client = ch or _default_client()
    params = {"org": org, "needles": list(needles), "ns": list(outside)}
    out: list[MarkParts] = []
    for table in (OPEN, EPISODES):
        rows = await client.query_all(_ROWS_NAMING_SQL.format(table=table), params)
        out += [MarkParts(str(r["namespace"]), str(r["source_uri"]), str(r["parts"])) for r in rows]
    return out


class OpenRead(NamedTuple):
    """An open mark as a read serves it: the mark, and the flags its row stores (the worst
    open part, whether it demotes its section, whether it sorts after the others)."""

    mark: Mark
    worst_state: str
    demotes: bool
    sorts_last: bool


def served_open_rows(
    scope: label_scope.LabelScope,
    shadows: Sequence[str],
    params: dict[str, Any],
    *,
    prefix: str,
    within: str = "",
    org: str = "org",
) -> str:
    """' AND ' and `served_open_term`; '' for no shadow."""
    term = served_open_term(scope, shadows, params, prefix=prefix, within=within, org=org)
    return f" AND {term}" if term else ""


def served_open_term(
    scope: label_scope.LabelScope,
    shadows: Sequence[str],
    params: dict[str, Any],
    *,
    prefix: str,
    within: str = "",
    org: str = "org",
) -> str:
    """The condition that keeps an open row of one of the derived shadows `shadows` only
    when its episode's newest version is one `scope` admits and not withheld, as
    `history_reads` judges an episode; '' for no shadow, and a target's rows are kept. An
    open row carries no label, and one shadow address holds in turn the documents of label
    sets a reader may not read: an open mark of the document a head replaced under another
    label, one carried through or raised from another text's parse, and one whose episode
    lost its stored versions hold the section and parts of a version the head's readers
    may not read, and their episodes are withheld or carry that version's label. The two
    tables are judged by key, not by version: an erasure rewrites each apart, at versions
    of its own (`steps_living_documents._scrub_decision_parts`). `within`, a term over the
    episodes' key columns, bounds the episodes read; with none they are read by point
    ranges of the episode key at the shadows' open rows, so a term over a whole namespace
    reads the episodes of its open set, however long its history. `org` names the
    parameter of the org; the values are bound in `params` under `prefix`."""
    if not shadows:
        return ""
    params[f"{prefix}_sh"] = sorted(shadows)
    names = label_scope.namespaces_sql(scope, params, prefix=prefix, shadows_only=True)
    within = within or (
        "(namespace, source_uri, cause, mark_id) IN (SELECT namespace, source_uri, cause,"
        f" mark_id FROM {OPEN} FINAL WHERE org = {{{org}:String}}"
        f" AND namespace IN {{{prefix}_sh:Array(String)}} AND tombstoned_at IS NULL)"
    )
    return (
        f"(namespace NOT IN {{{prefix}_sh:Array(String)}}"
        " OR (namespace, source_uri, cause, mark_id) IN ("
        f"SELECT namespace, source_uri, cause, mark_id FROM {EPISODES} FINAL"
        f" WHERE org = {{{org}:String}} AND {within} AND {names} AND withheld = 0))"
    )


def _served_open_set(
    scope: label_scope.LabelScope,
    params: dict[str, Any],
    marked: str,
    *,
    names: Sequence[str] | None = None,
) -> str:
    """'FROM <open table> FINAL WHERE …': the open rows, narrowed by `marked` (' AND …'
    terms over the open table), that `scope` serves, as a stale list's page keeps them
    (`stale_page`): under every name it reads documents under, a readable shadow included
    (`label_scope.key_sql`), or under `names` alone (its targets' own names and readable
    shadows), a shadow's only where its episode is served (`served_open_rows`), and only
    those of a document the condition admits (`_admitted_documents`, over the addresses of
    the open rows before the episode test, which the outer test narrows)."""
    if names is None:
        shadows = label_scope.reads_shadows(scope, scope.targets or ())
        keys = label_scope.key_sql(scope, params)
        open_set = (
            f"FROM {OPEN} FINAL WHERE org = {{org:String}} AND {keys}"
            f" AND tombstoned_at IS NULL{marked}"
        )
    else:
        params["names"] = list(names)
        shadows = [ns for ns in names if naming.is_shadow(ns)]
        open_set = (
            f"FROM {OPEN} FINAL WHERE org = {{org:String}} AND namespace IN"
            f" {{names:Array(String)}} AND tombstoned_at IS NULL{marked}"
        )
    served = served_open_rows(scope, shadows, params, prefix="so")
    return open_set + served + _admitted_documents(scope, params, open_set)


def _served_event_set(
    scope: label_scope.LabelScope,
    params: dict[str, Any],
    window: str,
    *,
    names: Sequence[str] | None = None,
) -> str:
    """'FROM <events table> WHERE …': the mark events of `window` (' AND …' terms over the
    events' columns) that `scope` serves, as `_served_open_set` keeps an open row, under
    every name the scope reads documents under or under `names` alone. An event carries
    no label: one under a shadow's name is kept only where its episode is served
    (`served_open_rows`, over the episodes of the window's events in the readable
    shadows), since the episode carries the label of the document version it describes,
    and every event only where the condition admits its document (`_admitted_documents`,
    read over the documents the window's events name)."""
    if names is None:
        shadows = label_scope.reads_shadows(scope, scope.targets or ())
        keys = label_scope.key_sql(scope, params)
        events = f"FROM {EVENTS} WHERE org = {{org:String}}{window} AND {keys}"
    else:
        params["names"] = list(names)
        shadows = [ns for ns in names if naming.is_shadow(ns)]
        events = (
            f"FROM {EVENTS} WHERE org = {{org:String}}{window}"
            " AND namespace IN {names:Array(String)}"
        )
    within = (
        "(namespace, source_uri, cause, mark_id) IN (SELECT namespace, source_uri, cause,"
        f" mark_id FROM {EVENTS} WHERE org = {{org:String}}{window}"
        " AND namespace IN {so_sh:Array(String)})"
    )
    served = served_open_rows(scope, shadows, params, prefix="so", within=within)
    return events + served + _admitted_documents(scope, params, events)


def _admitted_documents(scope: label_scope.LabelScope, params: dict[str, Any], rows: str) -> str:
    """' AND …', keeping the rows of a document `scope`'s condition admits. A mark row and
    an event carry no label column, so the document decides where the condition can leave
    one out: under a readable shadow's name and a target whose own rows it leaves out
    (`LabelScope.leaves_out`), read over the documents `rows` ('FROM … WHERE …' over a mark
    table) names under those names alone. A target it keeps whole passes by its name, the
    plain filter of those targets (`label_scope.every_row`). '' where no name is judged, as
    under the plain filter, which admits every document of its names."""
    targets = scope.targets or ()
    whole = [t for t in targets if not scope.leaves_out(t)]
    if len(whole) == len(targets) and not label_scope.reads_shadows(scope, targets):
        return ""
    admitted = label_scope.namespaces_sql(scope, params, prefix="sd")
    passed = judged = ""
    if whole:
        passed = label_scope.key_sql(label_scope.every_row(*whole), params, prefix="sw")
        judged = f" AND NOT ({passed})"
    check = (
        "(namespace, source_uri) IN (SELECT namespace, source_uri FROM loom.documents"
        f" FINAL WHERE org = {{org:String}} AND {admitted}"
        f" AND (namespace, source_uri) IN (SELECT namespace, source_uri {rows}{judged}))"
    )
    return f" AND ({passed} OR {check})" if passed else f" AND {check}"


async def open_reads(
    org: str, docs: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], list[OpenRead]]:
    """(namespace, source_uri) -> the open marks of each of `docs` the request may read, with
    their stored flags, over point ranges of the open table's key, a form field's worth of
    documents a statement; no identity column is read. A derived shadow's open row is read
    only when the request's label condition admits its episode (`served_open_rows`, over
    the episodes of the same documents); a target's are read whole. The statement reads
    every open row and episode at a shadow's address, those of a document of a set the
    caller does not read too, so with a shadow among `docs` the request holds its store
    figures back by the scope and the org (`request_work.withhold_store_parts_under`).
    With none it reads under the plain filter, whose granule at the edge of a target's
    rows can hold rows of a derived shadow sorted beside it, so it holds them back where
    the org may hold a labelled row (`request_work.withhold_store_parts_in`)."""
    wanted = sorted(set(docs))
    if not wanted:
        return {}
    params: dict[str, Any] = {"org": org, "docs": wanted, "limit": _OPEN_READ_MAX}
    admitted = ""
    if shadows := sorted({ns for ns, _ in wanted if naming.is_shadow(ns)}):
        scope = await label_scope.scope(org, [naming.target_of(ns) for ns in shadows])
        await request_work.withhold_store_parts_under(org, scope)
        within = "(namespace, source_uri) IN {docs:Array(Tuple(String, String))}"
        admitted = served_open_rows(scope, shadows, params, prefix="so", within=within)
    else:
        await request_work.withhold_store_parts_in(org)
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace, source_uri, section_key, toString(cause) AS cause,
               toString(mark_id) AS mark_id, section_path, repo_ids, code_namespaces,
               toString(worst_state) AS worst_state, demotes, sorts_last, first_commit,
               latest_commit, latest_commit_author, section_sha256, parts, opened_at,
               changed_at, tombstoned_at, version
        FROM {OPEN} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{docs:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL{admitted}
        LIMIT {{limit:UInt32}}
        """,
        params,
        "docs",
    )
    out: dict[tuple[str, str], list[OpenRead]] = defaultdict(list)
    for r in rows:
        read = OpenRead(
            mark_of(r), str(r["worst_state"]), bool(r["demotes"]), bool(r["sorts_last"])
        )
        out[(str(r["namespace"]), str(r["source_uri"]))].append(read)
    return dict(out)


async def repo_namespaces_page(
    org: str,
    repo_id: str,
    *,
    after: str,
    limit: int = NAMESPACES_PAGE,
    ch: _CHClient | None = None,
) -> list[str]:
    """The namespaces after `after`, in order, that may hold an open mark in `repo_id`, or
    a decision mark of one of its documents (`_repo_term`, as the stale list filters), at
    most `limit`: read without FINAL, so a namespace whose mark closed since may be among
    them (a read under FINAL checks again)."""
    params: dict[str, Any] = {"org": org, "after": after, "n": int(limit)}
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT namespace FROM {OPEN} WHERE org = {{org:String}}"
        f"{_repo_term(params, repo_id)} AND tombstoned_at IS NULL"
        " AND namespace > {after:String} ORDER BY namespace LIMIT {n:UInt32}",
        params,
    )
    return [str(r["namespace"]) for r in rows]


async def served_mark_namespaces(
    org: str, namespaces: Sequence[str], repo_id: str, *, ch: _CHClient | None = None
) -> list[str]:
    """Those of `namespaces`, in order, under which `repo_id` holds an open mark, or a
    decision mark of one of its documents, that the request's label scope serves, as a
    stale list's page keeps one (`stale_page`): a mark of a document the condition
    admits, and under a shadow's name only one whose episode it admits
    (`served_open_rows`). A `repo` list, and inspect's repository totals and flag
    precision, judge their readable candidates by it before they count toward the cap
    (`_served_names`): the names their pages read (`repo_namespaces_page`, without a label
    condition), each a namespace's own name or its derived shadow's, which stands for its
    target. Its caller holds the request's store figures back before its first page of
    candidates and runs this judgement apart from the request, as private work
    (`marks_read._served_marks`)."""

    def marks(scope: label_scope.LabelScope, params: dict[str, Any], names: list[str]) -> str:
        return _served_open_set(scope, params, _repo_term(params, repo_id), names=names)

    return await _served_names(org, namespaces, marks, ch)


async def _served_names(
    org: str,
    namespaces: Sequence[str],
    served: Callable[[label_scope.LabelScope, dict[str, Any], list[str]], str],
    ch: _CHClient | None,
) -> list[str]:
    """Those of `namespaces` (each a namespace's own name or its derived shadow's), in
    order, under which `served(scope, params, names)` ('FROM … WHERE …' over a mark table
    under the names `names` alone, its values bound in `params`) holds a row, under the
    scope of their targets. Each name is judged by the rows stored under it alone, so a
    row under a namespace's own name that the caller is not served decides nothing of the
    rows of its shadow. A target's own name is kept unless the scope leaves out rows
    stored there (`LabelScope.leaves_out`: a row carrying a removal the caller does not
    hold, or any removal where the removals could not be read, and every row under a
    read of shadows alone), and then judged. A shadow's name is judged where the scope
    reads a set of it (`label_scope.reads_shadows`), and dropped unread where it reads
    none or its target's own name is kept unread here. The judged names are read in one
    statement under their targets' scope; where nothing is judged no statement is sent,
    though the scopes' builds read the label state as any build does."""
    if not namespaces:
        return []
    targets = list(dict.fromkeys(naming.target_of(ns) for ns in namespaces))
    scope = await label_scope.scope(org, targets)
    kept = {ns for ns in namespaces if not naming.is_shadow(ns) and not scope.leaves_out(ns)}
    readable = set(label_scope.reads_shadows(scope, targets))
    judged = [
        ns
        for ns in namespaces
        if naming.target_of(ns) not in kept and (ns in readable or not naming.is_shadow(ns))
    ]
    if not judged:
        return [ns for ns in namespaces if ns in kept]
    if (judged_targets := list(dict.fromkeys(map(naming.target_of, judged)))) != targets:
        scope = await label_scope.scope(org, judged_targets)
    params: dict[str, Any] = {"org": org, "n": len(judged)}
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT namespace {served(scope, params, judged)} LIMIT {{n:UInt32}}", params
    )
    found = {str(r["namespace"]) for r in rows}
    return [ns for ns in namespaces if ns in kept or ns in found]


async def event_namespaces_page(
    org: str,
    repo_id: str,
    *,
    first: date,
    last: date,
    after: str,
    limit: int = NAMESPACES_PAGE,
    ch: _CHClient | None = None,
) -> list[str]:
    """The namespaces after `after`, in order, with a code mark opened or closed in
    `repo_id` from `first` to `last` (UTC days), at most `limit`: one key range of the
    events' sort key."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT namespace FROM {EVENTS} WHERE org = {{org:String}}"
        f"{_REPO_CODE_DAYS} AND namespace > {{after:String}} ORDER BY namespace"
        " LIMIT {n:UInt32}",
        {
            "org": org,
            "repo": repo_id,
            "first": first,
            "last": last,
            "after": after,
            "n": int(limit),
        },
    )
    return [str(r["namespace"]) for r in rows]


async def served_event_namespaces(
    org: str,
    namespaces: Sequence[str],
    repo_id: str,
    *,
    first: date,
    last: date,
    ch: _CHClient | None = None,
) -> list[str]:
    """Those of `namespaces`, in order, under which a code mark opened or closed in
    `repo_id` from `first` to `last` (UTC days) in an event the request's label scope
    serves (`_served_event_set`), as `served_mark_namespaces` judges a `repo` list's
    candidates: inspect's trend judges its readable candidates by it before they count
    toward its cap (`_served_names`), the names its pages read (`event_namespaces_page`,
    without a label condition), each a namespace's own name or its derived shadow's. Its
    caller holds the request's store figures back before its first page of candidates and
    runs this judgement apart from the request, as private work
    (`marks_read._served_events`)."""

    def events(scope: label_scope.LabelScope, params: dict[str, Any], names: list[str]) -> str:
        params.update({"repo": repo_id, "first": first, "last": last})
        return _served_event_set(scope, params, _REPO_CODE_DAYS, names=names)

    return await _served_names(org, namespaces, events, ch)


async def namespace_open_counts(
    org: str,
    namespaces: Sequence[str],
    *,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """namespace -> its open marks a person can act on (no tombstone, not of returned
    parts alone) on the documents `exclude` keeps and the request is served (`_alarming`),
    for those of `namespaces` that hold one: one grouped read over prefixes of the open
    table's key per piece of the names a form field carries (`label_scope.pieces`), under
    that piece's scope."""
    client = ch or _default_client()
    out: dict[str, int] = {}
    for piece in label_scope.pieces(namespaces):
        params: dict[str, Any] = {"org": org, "n": len(piece)}
        served = await _alarming(org, piece, params, exclude)
        rows = await client.query_all(
            f"SELECT namespace, count() AS marks {served} GROUP BY namespace LIMIT {{n:UInt32}}",
            params,
        )
        out.update({str(r["namespace"]): int(r["marks"]) for r in rows})
    return out


async def open_key_pages(
    org: str, repo_id: str, *, ch: _CHClient | None = None
) -> AsyncIterator[list[tuple[str, str]]]:
    """The documents with an open mark in `repo_id`, in key order, at most
    _REPO_OPEN_PAGE a page: the namespaces that may hold one, then the keys of their open
    marks in it."""
    client = ch or _default_client()
    namespaces = await _repo_namespaces(client, org, repo_id)
    if not namespaces:
        return
    after = ("", "")
    while True:
        rows = await client.query_all(
            f"SELECT DISTINCT namespace, source_uri FROM {OPEN} FINAL WHERE org = {{org:String}}"
            " AND namespace IN {nss:Array(String)} AND tombstoned_at IS NULL"
            " AND has(repo_ids, {repo:String})"
            " AND (namespace, source_uri) > ({ns:String}, {uri:String})"
            " ORDER BY namespace, source_uri LIMIT {n:UInt32}",
            {
                "org": org,
                "nss": namespaces,
                "repo": repo_id,
                "ns": after[0],
                "uri": after[1],
                "n": _REPO_OPEN_PAGE,
            },
        )
        page = [(str(r["namespace"]), str(r["source_uri"])) for r in rows]
        if page:
            yield page
        if len(page) < _REPO_OPEN_PAGE:
            return
        after = page[-1]


async def _repo_namespaces(client: _CHClient, org: str, repo_id: str) -> list[str]:
    """The namespaces that may hold an open mark in `repo_id`: a superset read without
    FINAL, a page of NAMESPACES_PAGE at a time (`repo_namespaces_page`)."""
    namespaces: list[str] = []
    while True:
        after = namespaces[-1] if namespaces else ""
        page = await repo_namespaces_page(org, repo_id, after=after, ch=client)
        namespaces += page
        if len(page) < NAMESPACES_PAGE:
            return namespaces


async def closed_by_delete(
    org: str, namespace: str, source_uri: str, since: datetime, *, ch: _CHClient | None = None
) -> list[Mark]:
    """The document's episodes closed `document_deleted` at or after `since`: those its
    newest delete closed when `since` is not after that delete's instant (a deleted
    document is not deleted again). A prefix of the episode key, at most one episode per
    section and cause, however many older ones the document holds."""
    rows = await (ch or _default_client()).query_all(
        f"{_DOCUMENT_EPISODES} AND closed_how = 'document_deleted'"
        " AND closed_at >= {since:DateTime64(3)} LIMIT {limit:UInt32}",
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "since": since,
            "limit": _OPEN_PER_DOCUMENT,
        },
    )
    return [mark_of(r) for r in rows]


async def history_reads(
    org: str, namespace: str, source_uri: str, *, limit: int, ch: _CHClient | None = None
) -> list[OpenRead]:
    """The episodes stored under `namespace` at the address with the flags each version
    stores, newest first, ties by id, at most `limit`: one key per episode, so a relocated
    episode reads once. Each is judged on its newest version by the request's label
    condition over the name's target (`label_scope.namespaces_sql`): a derived shadow's
    alone for a shadow, whose episodes carry the label of the document version each
    describes, so one of a set the reader does not read, one withheld, or one a build that
    wrote no label wrote, is neither served nor counted against `limit`; the target's own
    for a target. The condition binds the name, so the statement reads a prefix of the
    episode key, and the request holds its store figures back by the condition's scope
    and the org (`request_work.withhold_store_parts_under`): at a shadow's address the
    statement reads the episodes of every document there, and a granule at the edge of a
    target's rows can hold rows of a derived shadow sorted beside it."""
    scope = await label_scope.scope(org, [naming.target_of(namespace)])
    shadow = naming.is_shadow(namespace)
    held = scope if shadow else label_scope.without_shadows(scope)
    await request_work.withhold_store_parts_under(org, held)
    params: dict[str, Any] = {"org": org, "uri": source_uri, "limit": int(limit)}
    names = label_scope.namespaces_sql(held, params, shadows_only=shadow)
    rows = await (ch or _default_client()).query_all(
        f"SELECT * FROM {EPISODES} FINAL WHERE org = {{org:String}} AND {names}"
        " AND source_uri = {uri:String} AND withheld = 0"
        " ORDER BY opened_at DESC, mark_id LIMIT {limit:UInt32}",
        params,
    )
    return [
        OpenRead(mark_of(r), str(r["worst_state"]), bool(r["demotes"]), bool(r["sorts_last"]))
        for r in rows
    ]


def _repo_term(params: dict[str, Any], repo_id: str, *, prefix: str = "") -> str:
    """' AND …' for a repository filter, which a read under FINAL evaluates on each key's
    newest version (a section open in two repositories is under both): a mark with an
    open part in the repository, or a decision mark of one of the repository's own
    documents, since a decision part names no repository; '' for none. `prefix` names
    the parameters apart from those of the statement the term is nested in."""
    if not repo_id:
        return ""
    params[f"{prefix}repo"], params[f"{prefix}repo_doc"] = repo_id, address_prefix(repo_id)
    return (
        f" AND (has(repo_ids, {{{prefix}repo:String}}) OR (cause = 'decision'"
        f" AND startsWith(source_uri, {{{prefix}repo_doc:String}})))"
    )


def _cause_term(params: dict[str, Any], cause: str, *, prefix: str = "") -> str:
    """' AND …' keeping the marks of one cause; '' for every cause."""
    if not cause:
        return ""
    params[f"{prefix}cause"] = cause
    return f" AND toString(cause) = {{{prefix}cause:String}}"


class StaleKey(NamedTuple):
    """A document of a stale list: its oldest open alarm (or opening), whether every open
    mark sorts last, whether one demotes, and how many are open."""

    namespace: str
    source_uri: str
    since: datetime
    sorts_last: bool
    demotes: bool
    marks: int


# Where a stale list's first page starts: before every document.
STALE_START: tuple[bool, datetime, str, str] = (False, datetime(1970, 1, 1), "", "")

# A document's marks past a stale list's cursor, by its keyset, in a grouped read of the
# marks with no alias over the columns.
_PAST_CURSOR: Final = (
    "(min(sorts_last), min(ifNull(oldest_alarm_at, opened_at)), namespace, source_uri)"
    " > ({c_last:UInt8}, {c_since:DateTime64(3)}, {c_ns:String}, {c_uri:String})"
)


async def stale_page(
    org: str,
    namespaces: Sequence[str],
    *,
    repo_id: str,
    after: tuple[bool, datetime, str, str],
    limit: int,
    uri_prefixes: Sequence[str] = (),
    uri_contains: str = "",
    documents_term: Callable[[dict[str, Any]], str] | None = None,
    cause: str = "",
    ch: _CHClient | None = None,
) -> list[StaleKey]:
    """The documents of `namespaces` with an open mark (in `repo_id` when set, of `cause`
    when set), after the keyset `after` (sorts last, since, namespace, source_uri), in
    that order, at most `limit`. `uri_prefixes` and `documents_term` (a term over the two
    key columns that reads `loom.documents` under the request's label condition, its
    values set in the parameters) narrow the documents. The marks are read under every
    name the request's label scope reads documents under, a readable shadow included
    (`label_scope.key_sql`), and, since a mark holds no label column, for a scope that
    leaves rows out only those of the documents it admits, and of a shadow only the open
    rows whose episodes it admits (`served_open_rows`, over the episodes of the shadows'
    open rows): no page, cursor, `since` or count depends on a document or mark the
    caller cannot read. `documents_term` keeps only such documents already; with none,
    the label condition is read over the documents that hold an open mark the page keeps,
    past `after`, whose addresses bound its read of `loom.documents`. Those reads take
    every open row and document of the names in their granules, a hidden one's too, so
    the request's store figures are decided by the scope and the org before the statement
    (`request_work.decided_scope`), whatever it finds.

    A labelled write that moved a document into the derived shadow left a tombstone under
    the namespace, whose open marks stay open until the delete's effects close them. Where
    such a tombstone may be (`documents.judges_deleted_heads`), the page keeps a deleted
    document only where its address is judged by it across the namespace and the shadow,
    whatever the scope reads, so the tombstone takes no place on the page for any caller.
    The judgement reads the rows of both names at the shadow's addresses that hold a mark
    the page keeps. With no `documents_term`, a scope that leaves rows out judges in its
    read of the documents (`documents.judged_and`); the plain filter, which admits marks
    without reading their documents, leaves out the namespace's marked addresses whose
    deleted row the judgement would not keep (`documents.outranked_and`), so a marked
    address with no document row keeps its place. A `documents_term` judges with
    `include_superseded`, and keeps no deleted document without."""
    scope = await request_work.decided_scope(org, namespaces)
    params: dict[str, Any] = {
        "org": org,
        "c_last": int(after[0]),
        "c_since": _naive(after[1]),
        "c_ns": after[2],
        "c_uri": after[3],
        "lim": int(limit),
    }
    prefixes = prefixes_sql(params, uri_prefixes, contains=uri_contains)
    marked = _repo_term(params, repo_id) + _cause_term(params, cause) + prefixes
    shadows = label_scope.reads_shadows(scope, scope.targets or ())
    marked += served_open_rows(scope, shadows, params, prefix="so")
    where = marked + excluded_sql(params, documents_term)
    names = label_scope.key_sql(scope, params)
    if documents_term is None:
        kept = (
            f"SELECT namespace, source_uri FROM {OPEN} FINAL WHERE org = {{org:String}}"
            f" AND {names} AND tombstoned_at IS NULL{marked}"
            f" GROUP BY namespace, source_uri HAVING {_PAST_CURSOR}"
        )
        # The judgement reads the shadow's rows only at the addresses of kept marks.
        at_marks = f"{prefixes} AND source_uri IN (SELECT source_uri FROM ({kept}))"
        if scope.plain:
            where += await outranked_and(params, org, namespaces, scope, prefixes=at_marks)
        else:
            judged = await judged_and(params, org, namespaces, scope, prefixes=at_marks)
            admitted = label_scope.namespaces_sql(scope, params, prefix="sd")
            where += (
                " AND (namespace, source_uri) IN (SELECT namespace, source_uri FROM"
                f" loom.documents FINAL WHERE org = {{org:String}} AND {admitted}"
                f" AND (namespace, source_uri) IN ({kept}){judged})"
            )
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT namespace, source_uri, min(ifNull(oldest_alarm_at, opened_at)) AS since,
               max(demotes) AS demotes, min(sorts_last) AS sorts_last, count() AS marks
        FROM {OPEN} FINAL
        WHERE org = {{org:String}} AND {names}
          AND tombstoned_at IS NULL{where}
        GROUP BY namespace, source_uri
        HAVING (sorts_last, since, namespace, source_uri)
               > ({{c_last:UInt8}}, {{c_since:DateTime64(3)}}, {{c_ns:String}}, {{c_uri:String}})
        ORDER BY sorts_last, since, namespace, source_uri
        LIMIT {{lim:UInt32}}
        """,
        params,
    )
    return [
        StaleKey(
            str(r["namespace"]),
            str(r["source_uri"]),
            r["since"],
            bool(r["sorts_last"]),
            bool(r["demotes"]),
            int(r["marks"]),
        )
        for r in rows
    ]


def open_documents_term(
    org: str, scope: label_scope.LabelScope, repo_id: str, cause: str = ""
) -> Callable[[dict[str, Any]], str]:
    """A term over `namespace` and `source_uri` (a list's `exclude`) that keeps the
    documents with an open mark the request may read under `scope`, in `repo_id` when set,
    of `cause` when set. It reads every name the list reads documents under, a readable
    shadow included (`label_scope.read_names`), since a labelled document's marks are
    stored under the shadow, and a shadow's open row only when `scope` admits its episode
    (`served_open_rows`); the list's own condition decides which documents it serves."""
    names = label_scope.read_names(scope)
    shadows = label_scope.reads_shadows(scope, scope.targets or ())

    def term(params: dict[str, Any]) -> str:
        params["om_org"], params["om_ns"] = org, names
        narrowed = _repo_term(params, repo_id, prefix="om_")
        narrowed += _cause_term(params, cause, prefix="om_")
        narrowed += served_open_rows(scope, shadows, params, prefix="om_so", org="om_org")
        return (
            f"(namespace, source_uri) IN (SELECT namespace, source_uri FROM {OPEN} FINAL"
            " WHERE org = {om_org:String} AND namespace IN {om_ns:Array(String)}"
            f" AND tombstoned_at IS NULL{narrowed})"
        )

    return term


async def open_counts(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """source_uri -> how many marks are open on each of `uris` that has one, under the
    namespace's own name, whole: an open mark there is its document's own, which a read
    at the address serves whole (`open_reads`). Its one caller, a stewardship item's
    `open_marks`, passes only the addresses whose head there the caller's label scope
    serves (`document_reads.document_heads_split`), and a hidden one answers as no item
    before this read."""
    wanted = sorted(set(uris))
    if not wanted:
        return {}
    rows = await (ch or _default_client()).query_all(
        f"SELECT source_uri, count() AS marks FROM {OPEN} FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND source_uri IN {uris:Array(String)} AND tombstoned_at IS NULL"
        " GROUP BY source_uri LIMIT {n:UInt32}",
        {"org": org, "ns": namespace, "uris": wanted, "n": len(wanted)},
    )
    return {str(r["source_uri"]): int(r["marks"]) for r in rows}


async def open_summary(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> tuple[int, datetime | None]:
    """How many marks are open under the namespace's own name, and the earliest opening of
    an open part that is not back to the text (None when no open mark alarms), counting
    only the marks of the documents the request's label condition admits there
    (`_admitted_documents`): a mark holds no label column, so its document decides. The
    plain filter admits every document of the name, and reads none. Its one caller, the
    weekly reminder (`reminders.waiting`), reads it in the scope of no principal, which
    leaves out a document that carries a removal entry whose rule lapsed, and none stored
    in the derived shadow is counted."""
    scope = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    params: dict[str, Any] = {"org": org, "ns": namespace}
    marks = (
        f"FROM {OPEN} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND tombstoned_at IS NULL"
    )
    admitted = _admitted_documents(scope, params, marks)
    rows = await (ch or _default_client()).query_all(
        f"SELECT count() AS marks, min(oldest_alarm_at) AS oldest {marks}{admitted}", params
    )
    if not rows:
        return 0, None
    oldest: datetime | None = rows[0]["oldest"]
    return int(rows[0]["marks"]), oldest


async def _alarming(
    org: str,
    targets: Sequence[str],
    params: dict[str, Any],
    exclude: Callable[[dict[str, Any]], str] | None = None,
) -> str:
    """'FROM <open table> FINAL WHERE …': the open marks under the own names of `targets`
    that alarm (some open part is not back to the text), on the documents `exclude` keeps
    (`excluded_sql`) and the request's label condition admits (`_served_open_set`, over
    the targets' own rows, `label_scope.without_shadows`): a worklist entry is addressed in
    its namespace, and `namespace.list_mine` counts a namespace's marks beside its drafts,
    which it counts under the namespace's own name. The statement reads the open rows and
    documents of the names in the granules it takes, a hidden document's too, so the
    request's store figures are decided by the scope and the org before it
    (`request_work.decided_scope`), whatever it finds."""
    scope = await request_work.decided_scope(org, targets)
    marked = " AND returned_only = 0" + excluded_sql(params, exclude)
    return _served_open_set(label_scope.without_shadows(scope), params, marked)


async def open_count(
    org: str,
    namespace: str,
    cap: int,
    *,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> int:
    """How many open marks of the namespace alarm on the documents the request is served
    and `exclude` keeps (`_alarming`), counted up to `cap`."""
    params: dict[str, Any] = {"org": org, "cap": int(cap)}
    served = await _alarming(org, [namespace], params, exclude)
    rows = await (ch or _default_client()).query_all(
        f"SELECT count() AS n FROM (SELECT 1 {served} LIMIT {{cap:UInt32}})", params
    )
    return int(rows[0]["n"]) if rows else 0


async def open_oldest(
    org: str,
    namespace: str,
    limit: int,
    *,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The open marks of the namespace that alarm on the documents the request is served
    and `exclude` keeps (`_alarming`), which the statement leaves out before its LIMIT,
    the oldest alarm first, at most `limit`: `source_uri`, `section_key`, `section_path`,
    `mark_id`, `worst_state` and `since`."""
    params: dict[str, Any] = {"org": org, "limit": int(limit)}
    served = await _alarming(org, [namespace], params, exclude)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT source_uri, section_key, section_path, toString(mark_id) AS mark_id,
               toString(worst_state) AS worst_state, ifNull(oldest_alarm_at, opened_at) AS since
        {served}
        ORDER BY since, source_uri, section_key
        LIMIT {{limit:UInt32}}
        """,
        params,
    )


async def namespace_states(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """ "<cause>.<worst state>" -> the open marks of the namespace the request's label
    scope serves (`_served_open_set`), under its name and the shadow sets the scope reads.
    The statement reads the open rows and documents of those names, a hidden one's too,
    so the request's store figures are decided by the scope and the org before it
    (`request_work.decided_scope`)."""
    scope = await request_work.decided_scope(org, [namespace])
    params: dict[str, Any] = {"org": org}
    rows = await (ch or _default_client()).query_all(
        "SELECT toString(cause) AS cause, toString(worst_state) AS state, count() AS marks"
        f" {_served_open_set(scope, params, '')} GROUP BY cause, state LIMIT 100",
        params,
    )
    return {f"{r['cause']}.{r['state']}": int(r["marks"]) for r in rows}


async def repo_open_count(
    org: str, namespaces: Sequence[str], repo_id: str, *, ch: _CHClient | None = None
) -> int:
    """How many code marks of `namespaces` open in `repo_id` the request's label scope
    serves (`_served_open_set`), under their names and the shadow sets it reads: one
    statement per piece of the names that a form field carries (`label_scope.pieces`),
    under that piece's scope, its store figures decided by that scope first
    (`request_work.decided_scope`). No namespace, no read."""
    client = ch or _default_client()
    count = 0
    for piece in label_scope.pieces(namespaces):
        scope = await request_work.decided_scope(org, piece)
        params: dict[str, Any] = {"org": org, "repo": repo_id}
        served = _served_open_set(
            scope, params, " AND cause = 'code' AND has(repo_ids, {repo:String})"
        )
        rows = await client.query_all(f"SELECT count() AS open {served}", params)
        count += int(rows[0]["open"]) if rows else 0
    return count


async def daily_events(
    org: str,
    namespaces: Sequence[str],
    repo_id: str,
    *,
    first: date,
    last: date,
    ch: _CHClient | None = None,
) -> dict[date, tuple[int, int]]:
    """day -> (code marks opened, closed) in `repo_id` and `namespaces`, from `first` to
    `last` (UTC days), in the events the request's label scope serves
    (`_served_event_set`), under their names and the shadow sets it reads: a key range of
    the events' sort key, one statement per piece of the names that a form field carries
    (`label_scope.pieces`), under that piece's scope, its store figures decided by that
    scope first (`request_work.decided_scope`). A day with neither is absent. No
    namespace, no read."""
    client = ch or _default_client()
    out: dict[date, tuple[int, int]] = {}
    for piece in label_scope.pieces(namespaces):
        scope = await request_work.decided_scope(org, piece)
        params: dict[str, Any] = {
            "org": org,
            "repo": repo_id,
            "first": first,
            "last": last,
            "n": (last - first).days + 1,
        }
        events = _served_event_set(scope, params, _REPO_CODE_DAYS)
        rows = await client.query_all(
            "SELECT day, countIf(event = 'opened') AS raised,"
            f" countIf(event = 'closed') AS cleared {events}"
            " GROUP BY day ORDER BY day LIMIT {n:UInt32}",
            params,
        )
        for r in rows:
            day = date.fromisoformat(str(r["day"]))
            raised, cleared = out.get(day, (0, 0))
            out[day] = (raised + int(r["raised"]), cleared + int(r["cleared"]))
    return out


async def repository_counts(
    pairs: Sequence[tuple[str, str]], *, since_s: int = 86_400, ch: _CHClient | None = None
) -> dict[tuple[str, str], tuple[int, int]]:
    """(org, repo_id) -> (episodes opened, episodes closed) in the last `since_s` seconds,
    for code marks: point ranges of the events' key over the last days."""
    if not pairs:
        return {}
    rows = await (ch or _default_client()).query_all(
        "SELECT org, repo_id,"
        " countIf(event = 'opened' AND at >= now64(3) - INTERVAL {s:UInt32} SECOND) AS raised,"
        " countIf(event = 'closed' AND at >= now64(3) - INTERVAL {s:UInt32} SECOND) AS cleared"
        f" FROM {EVENTS} WHERE (org, repo_id) IN {{pairs:Array(Tuple(String, String))}}"
        " AND day >= toDate(now64(3) - INTERVAL {s:UInt32} SECOND) AND cause = 'code'"
        " GROUP BY org, repo_id LIMIT 1000",
        {"pairs": sorted(set(pairs)), "s": int(since_s)},
    )
    return {(str(r["org"]), str(r["repo_id"])): (int(r["raised"]), int(r["cleared"])) for r in rows}


async def precision_counts(
    org: str,
    repo_id: str,
    namespaces: Sequence[str],
    *,
    since: datetime,
    ch: _CHClient | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """The code parts of `repo_id` in `namespaces` closed since `since`, counted by channel,
    state at close, change kind, definition kind, close, closer and format_only: 30 days of
    one repository's events, one key range. And the open code marks of `namespaces` in the
    repository whose oldest alarm was raised before `since`, or, when every part is
    returned (no alarm), that were opened before `since`. Each counts only what the
    request's label scope serves (`_served_event_set`, `_served_open_set`), under the names
    and the shadow sets it reads: two statements per piece of the names that a form field
    carries (`label_scope.pieces`), under that piece's scope, its store figures decided by
    that scope first (`request_work.decided_scope`), and the pieces' counts added. No
    namespace, no read."""
    client = ch or _default_client()
    by_kind: dict[tuple[Any, ...], int] = defaultdict(int)
    open_old = 0
    for piece in label_scope.pieces(namespaces):
        scope = await request_work.decided_scope(org, piece)
        window = {"org": org, "repo": repo_id, "since": _naive(since)}
        closes, olds = dict(window), dict(window)
        parts = _served_event_set(
            scope,
            closes,
            " AND repo_id = {repo:String} AND day >= toDate({since:DateTime64(3)})"
            " AND at >= {since:DateTime64(3)} AND event = 'part_closed' AND cause = 'code'",
        )
        old = _served_open_set(
            scope,
            olds,
            " AND cause = 'code' AND has(repo_ids, {repo:String})"
            " AND ifNull(oldest_alarm_at, opened_at) < {since:DateTime64(3)}",
        )
        rows, found = await gather_or_cancel(
            client.query_all(
                f"SELECT {', '.join(_PRECISION_KINDS)}, count() AS closed {parts}"
                f" GROUP BY {', '.join(_PRECISION_KINDS)}"
                f" ORDER BY {', '.join(_PRECISION_KINDS)} LIMIT 10000",
                closes,
            ),
            client.query_all(f"SELECT count() AS open_old {old}", olds),
        )
        for r in rows:
            by_kind[tuple(r[k] for k in _PRECISION_KINDS)] += int(r["closed"])
        open_old += int(found[0]["open_old"]) if found else 0
    counted = [
        {**dict(zip(_PRECISION_KINDS, kind, strict=True)), "closed": closed}
        for kind, closed in sorted(by_kind.items())
    ]
    return counted, open_old


async def insert(
    table: str, rows: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None
) -> None:
    """Write `rows` into one of the mark tables in one synchronous insert, visible to the
    next FINAL read; nothing for no rows."""
    if not rows:
        return
    assert table in (EPISODES, OPEN, EVENTS), table
    await (ch or _default_client()).insert(
        table, [dict(r) for r in rows], settings={"async_insert": 0}
    )
