"""`loom.discussion_turns`: the turn map of one revision of a meeting or chat document
(docs/architecture/discussion-contract.md).

One row per (namespace, source_uri, revision), its turns as parallel arrays in turn
order. A map is written after its document row, at the row's own revision, and read by
key: a read names the revisions it serves. The table is the one home of a meeting's
topic, participants, recording start and link. ClickHouse under either storage
authority.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypedDict, cast

from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.discussion import Kind, Participant, TimePrecision, Turn, TurnMap

if TYPE_CHECKING:
    from server.knowledge.store.documents import DocumentRow

TABLE = "loom.discussion_turns"
# The columns a read without turns takes: no array of turns.
_HEADER = (
    "namespace, source_uri, revision, kind, item_type, item_time, time_precision, "
    "recording_start, recording_link, recording_files, topic, participants, "
    "confidence_available"
)
_TURNS = (
    "turn_speaker, turn_speaker_ref, turn_start_ms, turn_end_ms, turn_file, turn_said_at, "
    "turn_char_start, turn_char_end, turn_permalink, turn_confidence, low_confidence"
)
_KEYS = "(namespace, source_uri, revision) IN {keys:Array(Tuple(String, String, UInt64))}"
# A delete returns once every replica holds its mask, as the retired purge's do.
_DELETE_SETTINGS = {"lightweight_deletes_sync": 2}

# (namespace, source_uri, revision)
MapKey = tuple[str, str, int]


class TurnRow(TypedDict):
    """A full `loom.discussion_turns` row."""

    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    source_uri: str
    revision: int
    doc_id: str
    kind: str
    item_type: str
    item_time: datetime | None
    time_precision: str
    recording_start: datetime | None
    recording_link: str
    recording_files: int
    topic: str
    participants: str
    participant_emails: list[str]
    speaker_keys: list[str]
    confidence_available: int
    turn_speaker: list[str]
    turn_speaker_ref: list[int]
    turn_start_ms: list[int]
    turn_end_ms: list[int]
    turn_file: list[int]
    turn_said_at: list[datetime | None]
    turn_char_start: list[int]
    turn_char_end: list[int]
    turn_permalink: list[str]
    turn_confidence: list[float]
    low_confidence: list[tuple[int, int, float, int]]
    version: int


def _score(stored: float) -> float:
    """A confidence as written, from its Float32 column: rounded to 7 significant digits,
    a Float32's precision, which gives back a score of up to 7 that a vendor wrote, so
    0.42 reads 0.42 rather than 0.41999998688697815."""
    return float(f"{stored:.7g}")


def turn_row(doc: DocumentRow, turn_map: TurnMap, *, version: int) -> TurnRow:
    """The row of `turn_map` at `doc`'s key, with its identity and `doc_id`. An unknown
    offset is -1, an unknown time NULL and an unknown confidence NaN."""
    turns = turn_map.turns
    return TurnRow(
        org=doc.org,
        namespace=doc.namespace,
        agent=doc.agent,
        user_id=doc.user_id,
        session_id=doc.session_id,
        source_uri=doc.source_uri,
        revision=doc.revision,
        doc_id=doc.doc_id,
        kind=turn_map.kind,
        item_type=turn_map.item_type,
        item_time=turn_map.item_time,
        time_precision=turn_map.time_precision,
        recording_start=turn_map.recording_start,
        recording_link=turn_map.recording_link,
        recording_files=turn_map.recording_files,
        topic=turn_map.topic,
        participants=json.dumps(
            [
                {"name": p.name, "email": p.email, "store_id": p.store_id}
                for p in turn_map.participants
            ]
        ),
        participant_emails=list(turn_map.emails()),
        speaker_keys=list(turn_map.speaker_keys()),
        confidence_available=int(turn_map.confidence_available),
        turn_speaker=[t.speaker for t in turns],
        turn_speaker_ref=[t.speaker_ref for t in turns],
        turn_start_ms=[_known(t.offset_start_ms) for t in turns],
        turn_end_ms=[_known(t.offset_end_ms) for t in turns],
        turn_file=[t.recording_file for t in turns],
        turn_said_at=[t.said_at for t in turns],
        turn_char_start=[t.char_start for t in turns],
        turn_char_end=[t.char_end for t in turns],
        turn_permalink=[t.permalink for t in turns],
        turn_confidence=[math.nan if t.asr_confidence is None else t.asr_confidence for t in turns],
        low_confidence=list(turn_map.low_confidence),
        version=version,
    )


def _known(ms: int | None) -> int:
    return -1 if ms is None else ms


def turn_map_of(row: Mapping[str, Any], *, with_turns: bool) -> TurnMap:
    """The map a row read back holds; without `with_turns`, a read of the header columns
    only, the map has no turn and no low-confidence span."""
    people = tuple(
        Participant(
            str(p.get("name") or ""), str(p.get("email") or ""), str(p.get("store_id") or "")
        )
        for p in json.loads(row.get("participants") or "[]")
    )
    turns: tuple[Turn, ...] = ()
    spans: tuple[tuple[int, int, float, int], ...] = ()
    if with_turns:
        columns = zip(
            row["turn_speaker"],
            row["turn_speaker_ref"],
            row["turn_start_ms"],
            row["turn_end_ms"],
            row["turn_file"],
            row["turn_said_at"],
            row["turn_char_start"],
            row["turn_char_end"],
            row["turn_permalink"],
            row["turn_confidence"],
            strict=True,
        )
        turns = tuple(
            Turn(
                turn_id=n,
                speaker=str(speaker),
                speaker_ref=int(ref),
                offset_start_ms=None if start < 0 else int(start),
                offset_end_ms=None if end < 0 else int(end),
                said_at=as_aware_utc(said_at),
                char_start=int(char_start),
                char_end=int(char_end),
                permalink=str(permalink),
                asr_confidence=None if math.isnan(score) else _score(score),
                recording_file=int(file),
            )
            for n, (
                speaker,
                ref,
                start,
                end,
                file,
                said_at,
                char_start,
                char_end,
                permalink,
                score,
            ) in enumerate(columns, 1)
        )
        spans = tuple((int(a), int(b), _score(s), int(o)) for a, b, s, o in row["low_confidence"])
    return TurnMap(
        kind=cast(Kind, str(row["kind"])),  # the table holds what a TurnMap wrote
        item_type=str(row["item_type"]),
        item_time=as_aware_utc(row.get("item_time")),
        time_precision=cast(TimePrecision, str(row["time_precision"])),
        recording_start=as_aware_utc(row.get("recording_start")),
        recording_link=str(row.get("recording_link") or ""),
        topic=str(row.get("topic") or ""),
        participants=people,
        turns=turns,
        low_confidence=spans,
        confidence_available=bool(row.get("confidence_available")),
        recording_files=int(row.get("recording_files") or 0),
    )


async def write_turn_maps(
    items: Sequence[tuple[DocumentRow, TurnMap]], *, ch: _CHClient | None = None
) -> None:
    """Insert each map at its document row's key, in one statement. Each key is one no
    map holds: a new revision's, or one its writer read empty under sequential reads."""
    if not items:
        return
    version = time.time_ns()
    rows = [turn_row(doc, tm, version=version) for doc, tm in items]
    await (ch or _default_client()).insert(
        TABLE, cast(list[dict[str, Any]], rows), settings={"async_insert": 0}
    )


async def turn_maps(
    org: str, namespace: str, pairs: Sequence[tuple[str, int]]
) -> dict[tuple[str, int], TurnMap]:
    """(source_uri, revision) -> the map of each of `pairs` in `namespace` that has one."""
    found = await turn_maps_many(org, [(namespace, uri, revision) for uri, revision in pairs])
    return {(uri, revision): tm for (_ns, uri, revision), tm in found.items()}


async def turn_maps_many(
    org: str, keys: Sequence[MapKey], *, with_turns: bool = True, ch: _CHClient | None = None
) -> dict[MapKey, TurnMap]:
    """The map of each of `keys` that has one, keyed reads of a form field's worth of keys
    each; without `with_turns` the turn arrays are not read. No key, no read."""
    wanted = sorted(set(keys))
    if not wanted:
        return {}
    columns = f"{_HEADER}, {_TURNS}" if with_turns else _HEADER
    # No LIMIT: the keys bound the answer at one row each, and with a LIMIT ClickHouse
    # reads the wide columns in a second pass over the same granules.
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT {columns} FROM {TABLE} FINAL WHERE org = {{org:String}} AND {_KEYS}",
        {"org": org, "keys": wanted},
        "keys",
    )
    return {
        (str(r["namespace"]), str(r["source_uri"]), int(r["revision"])): turn_map_of(
            r, with_turns=with_turns
        )
        for r in rows
    }


# S-F1: the newest map's header of each document, no array of turns.
_ITEM_ROWS = f"""SELECT source_uri, revision, topic, recording_link, participant_emails,
  recording_files
FROM {TABLE} FINAL
WHERE org = {{org:String}} AND namespace = {{ns:String}} AND source_uri IN {{uris:Array(String)}}
ORDER BY source_uri, revision DESC
LIMIT 1 BY source_uri"""


async def item_rows(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """source_uri -> the newest map's topic, recording link, participant emails and
    recording file count, for each of `uris` that has a map. No uri, no read."""
    params = {"org": org, "ns": namespace, "uris": sorted(set(uris))}
    rows = await query_all_sliced(ch or _default_client(), _ITEM_ROWS, params, "uris")
    return {str(r["source_uri"]): r for r in rows}


async def has_turn_map(
    org: str, namespace: str, uri: str, revision: int, *, ch: _CHClient | None = None
) -> bool:
    """Whether any version of a map is stored at the key. A caller that writes when there
    is none reads this under `sequential_reads()`: a lagging replica would answer none."""
    row = await (ch or _default_client()).query_one(
        f"SELECT 1 AS found FROM {TABLE} WHERE org = {{org:String}}"
        " AND namespace = {namespace:String} AND source_uri = {uri:String}"
        " AND revision = {revision:UInt64} LIMIT 1",
        {"org": org, "namespace": namespace, "uri": uri, "revision": revision},
    )
    return row is not None


async def revisions_of(
    ch: _CHClient, org: str, namespace: str, uris: Sequence[str]
) -> set[tuple[str, int]]:
    """The (source_uri, revision) of every map stored for these addresses, any version.
    `uris` fits one bound parameter (`ch_params.chunks`)."""
    rows = await ch.query_all(
        f"SELECT DISTINCT source_uri, revision FROM {TABLE}"
        " WHERE org = {org:String} AND namespace = {namespace:String}"
        " AND source_uri IN {uris:Array(String)}",
        {"org": org, "namespace": namespace, "uris": list(uris)},
    )
    return {(str(r["source_uri"]), int(r["revision"])) for r in rows}


async def delete_revisions(
    ch: _CHClient, org: str, namespace: str, pairs: Sequence[tuple[str, int]]
) -> None:
    """Delete every version of the maps at these (source_uri, revision) pairs. `pairs`
    fits one bound parameter."""
    await ch.execute(
        f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{namespace:String}}"
        " AND (source_uri, revision) IN {pairs:Array(Tuple(String, UInt64))}",
        {"org": org, "namespace": namespace, "pairs": [tuple(p) for p in pairs]},
        settings=_DELETE_SETTINGS,
    )


__all__ = [
    "TABLE",
    "MapKey",
    "TurnRow",
    "delete_revisions",
    "has_turn_map",
    "item_rows",
    "revisions_of",
    "turn_map_of",
    "turn_maps",
    "turn_maps_many",
    "turn_row",
    "write_turn_maps",
]
