"""`memory.search` at a past time beside a version the reader's label scope leaves out at
a key it reads.

The set a search at another time ranks (`store.past_time_search.as_of_set`) picks each
key's head at the record bound from the versions the label condition admits, as the
bounds of a read by key and the statement that names a list's keys take them: a hidden
row of the head version, a hidden delete of it or after the bound, or a hidden
consolidation after the bound, then changes neither the version a hit shows, nor whether
the key is a hit, nor what the answer counts. Whether a version the reader may read
decides at the bound is judged over every version, as a list judges it, so a key whose
deciding version is hidden answers as one the namespace never held; about a world time,
a key whose readable head starts after that time is ranked where the reader may read a
live version of it, and the guards drop it when the version that decides is hidden, as
in the namespace without that version. A hidden version that is `high`, one an expiry
anonymized at or above the head, or one a consolidation wrote at or before the bound
leaves the key out.

Each case runs the whole search on clickhouse-local over two namespaces and compares
the answers and the statements the request counts, with their parameters."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import label_scope, pg, request_work
from server.core.past_time import record_bound_ns
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import past_time as reads
from server.memory.app.search import past_time as search
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from tests.unit._past_time_labels import (
    HIDDEN,
    MINE,
    NS,
    ORG,
    READER,
    REMOVAL,
    SHADOW,
    SHARED,
    THEIRS,
    Recorded,
)
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, ddl_less_vector_codec
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# When a key is first written, a time after it, the time asked and a time after that.
_WRITTEN, _BETWEEN, _ASKED, _LATER = (datetime(2026, 1, d, tzinfo=UTC) for d in (1, 2, 3, 4))
_NOW = datetime(2026, 2, 1, tzinfo=UTC)
_QUERY = "harbor crane"
# The query's vector; each text's stored vector is nearer it the smaller its second value.
_ASKED_VECTOR = [1.0, 0.0, 0.0]
# The text of the key `m` the reader reads, and of the hidden version beside it: as a
# row of one version, the hidden one's state orders above the readable one's
# (`store.past_time_search._HEAD_ORDER`).
_READABLE_TEXT = "harbor crane mike, shared"
_HIDDEN_TEXT = "harbor crane mike, kept"


@dataclass(frozen=True, slots=True)
class _Version:
    """One version of a key of agent `a`: its name, label set and removals, its text and
    the second value of its text's stored vector, when it was recorded (or its stamp),
    when it is stated to hold from, whether it is a delete, its status, its sensitivity,
    its tags, the reason it was redacted at its record time ('' for none), when it
    expires (None for never), and its life's first write."""

    namespace: str
    key: str
    label: tuple[int, tuple[str, ...]]
    text: str
    near: float
    removed: tuple[str, ...] = ()
    at: datetime = _WRITTEN
    valid_at: datetime | None = None
    deleted: bool = False
    status: str = "active"
    sensitivity: str = ""
    tags: tuple[str, ...] = ()
    redaction: str = ""
    expires_at: datetime | None = None
    first_write: datetime = _WRITTEN

    @property
    def sha(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


def _at(when: datetime | None) -> str:
    return "NULL" if when is None else f"'{when:%Y-%m-%d %H:%M:%S}'"


_ROW_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,"
    " label_set_id, input_namespaces, reach_removed, created_at, updated_at, memory_id,"
    " valid_at, tombstoned_at, status, content_sha256, sensitivity, tags, redacted_at,"
    " redaction_reason, expires_at"
)
_EMBEDDING_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,"
    " content_excerpt, embedding_model, embedding_dim, embedding, version, content_sha256,"
    " label_set_id, reach_removed, tombstoned_at, status, created_at"
)


def _row(v: _Version) -> str:
    set_id, entries = v.label
    return (
        f"('{ORG}', '{v.namespace}', 'a', '-', '-', '{v.key}', 'semantic', '{v.text}',"
        f" {record_bound_ns(v.at)}, {set_id}, {list(entries)}, {list(v.removed)},"
        f" {_at(v.first_write)}, {_at(v.at)}, '{uuid.uuid5(uuid.NAMESPACE_URL, v.key)}',"
        f" {_at(v.valid_at)}, {_at(v.at if v.deleted else None)}, '{v.status}', '{v.sha}',"
        f" '{v.sensitivity}', {list(v.tags)}, {_at(v.at if v.redaction else None)},"
        f" '{v.redaction}', {_at(v.expires_at)})"
    )


def _embedding(v: _Version) -> str:
    set_id, _ = v.label
    return (
        f"('{ORG}', '{v.namespace}', 'a', '-', '-', '{v.key}', 'semantic', 'private',"
        f" '{v.text}', 'm', 3, [1.0, {v.near}, 0.0], {record_bound_ns(v.at)}, '{v.sha}',"
        f" {set_id}, {list(v.removed)}, {_at(v.at if v.deleted else None)}, '{v.status}',"
        f" {_at(_WRITTEN)})"
    )


# Two keys the reader reads, written before the time asked and unchanged since.
_OTHERS = (
    _Version(NS, "a", SHARED, "harbor crane alpha", 0.1),
    _Version(NS, "z", SHARED, "harbor crane zulu", 0.3),
)


def _readable(way: str, **fields: Any) -> _Version:
    """A version of `m` the reader reads, in the name a version hidden in `way` is not in:
    the namespace beside another person's kept version in the shadow, and the reader's
    own kept version in the shadow beside one written under the removal."""
    fields = {"text": _READABLE_TEXT, "near": 0.2} | fields
    if way == "kept-for-another":
        return _Version(NS, "m", SHARED, **fields)
    return _Version(SHADOW, "m", MINE, **fields)


def _hidden(way: str, **fields: Any) -> _Version:
    """A version of `m` hidden from the reader in `way`, its stored vector the nearest the
    query: kept for another person in the shadow, or written to the namespace under the
    removal."""
    fields = {"text": _HIDDEN_TEXT, "near": 0.05} | fields
    if way == "kept-for-another":
        return _Version(SHADOW, "m", THEIRS, **fields)
    return _Version(NS, "m", SHARED, removed=(REMOVAL,), **fields)


def _setup(history: tuple[_Version, ...], heads: tuple[_Version, ...]) -> list[str]:
    """The keys `_OTHERS` and the history `history`, whose heads today are `heads`, each
    with its text's stored vector."""
    history, heads = (*_OTHERS, *history), (*_OTHERS, *heads)
    return [
        ddl("memory"),
        ddl("memory_versions"),
        ddl_less_vector_codec("memory_embeddings"),
        ddl("namespaces"),
        ddl("org_retention"),
        f"INSERT INTO loom.memory_versions ({_ROW_COLUMNS})"
        f" VALUES {', '.join(_row(v) for v in history)}",
        f"INSERT INTO loom.memory ({_ROW_COLUMNS}) VALUES {', '.join(_row(v) for v in heads)}",
        f"INSERT INTO loom.memory_embeddings ({_EMBEDDING_COLUMNS})"
        f" VALUES {', '.join(_embedding(v) for v in heads)}",
    ]


class _Embedder:
    model_name = "m"

    async def embed(self, text: str) -> list[float]:
        return list(_ASKED_VECTOR)


@pytest.fixture
def clickhouse(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Each search runs on clickhouse-local under the ClickHouse authority and the
    reader's label scope, with no erasure unfinished, no deletion to probe and no shared
    copy, on a clock that stands still at `_NOW`: `clickhouse(setup)` installs a client
    over a database `setup` makes."""

    async def load(org: str, targets: tuple[str, ...] | None) -> Any:
        return replace(READER, targets=targets)

    async def no_erasure(*_: Any) -> reads.Fence:
        return reads.Fence()

    async def no_sizes(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        return [], [[] for _ in probes]

    async def no_codes(_limit: int) -> str:
        return ""

    async def shares_nothing(*_a: Any, **_k: Any) -> reads.SharedSet:
        return reads.SharedSet()

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(reads, "_fence", no_erasure)
    monkeypatch.setattr(reads.store, "ledger_and_sizes", no_sizes)
    monkeypatch.setattr(reads, "shared_at", shares_nothing)
    monkeypatch.setattr(reads.time, "time", ManualClock(t=_NOW.timestamp()).time)
    monkeypatch.setattr(reads, "utc_now", lambda: _NOW)
    monkeypatch.setattr(search.store, "codes_settings", no_codes)
    monkeypatch.setattr(search, "get_embedder", lambda: _Embedder())
    monkeypatch.setattr(search, "_schedule_exposure", lambda *_a: None)
    made = iter(range(100))

    def install(setup: list[str]) -> Recorded:
        ch = Recorded(tmp_path / f"db-{next(made)}", setup)
        monkeypatch.setattr(reads, "get_client", lambda: ch)
        monkeypatch.setattr(search, "get_client", lambda: ch)
        monkeypatch.setattr(ch_module, "get_client", lambda: ch)
        return ch

    return install


async def _search(
    clickhouse: Any,
    history: tuple[_Version, ...],
    heads: tuple[_Version, ...],
    *,
    world_time: bool,
    world: datetime = _ASKED,
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """What a search at the time asked, about the record alone or about `world` as a
    world time too, answers over a namespace whose history holds `history` and whose
    heads today are `heads`, and the statements the request counted."""
    ch = clickhouse(_setup(history, heads))
    times = {"known_as_of": _ASKED} | ({"as_of": world} if world_time else {})
    input = MemorySearchInput(org=ORG, namespace=NS, query=_QUERY, **times)
    instants = search.asked("memory.search", input)
    assert instants is not None
    with request_work.http_owner({}):
        out = await search.search_at(input, instants)
    return out.model_dump(), ch.counted()


def _hits(answer: Any) -> list[tuple[str, str]]:
    return [(hit["memory_key"], hit["content_excerpt"]) for hit in answer["results"]]


def _heads(versions: tuple[_Version, ...]) -> tuple[_Version, ...]:
    """The heads today of the key `m` whose history holds `versions`: each name's newest."""
    newest: dict[str, _Version] = {}
    for v in versions:
        if v.namespace not in newest or v.at >= newest[v.namespace].at:
            newest[v.namespace] = v
    return tuple(newest.values())


async def _both(
    clickhouse: Any,
    held: tuple[_Version, ...],
    hidden: tuple[_Version, ...],
    *,
    world_time: bool,
) -> tuple[tuple[Any, Any], tuple[Any, Any]]:
    """The search over a namespace whose history holds `held` and `hidden`, and over one
    whose history holds `held` alone, each with its heads today (`_heads`)."""
    both = (*held, *hidden)
    with_hidden = await _search(clickhouse, both, _heads(both), world_time=world_time)
    without = await _search(clickhouse, held, _heads(held), world_time=world_time)
    return with_hidden, without


# The hits of a search that serves the key `m` with the version the reader reads, and
# of one that serves no version of it.
_SERVED = [
    ("a", "harbor crane alpha (#a)"),
    ("m", f"{_READABLE_TEXT} (#m)"),
    ("z", "harbor crane zulu (#z)"),
]
_WITHOUT_M = [hit for hit in _SERVED if hit[0] != "m"]


@pytest.mark.parametrize("readable_status", ["active", "superseded"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_row_of_the_head_version_changes_no_hit(
    clickhouse: Any, way: str, readable_status: str
) -> None:
    """A key whose head version at the time asked has a row the reader reads and a hidden
    row in the other name, in another status and with another text, answers and counts,
    with the statements the request counts and their parameters, as in the namespace
    without the hidden row: a hit with the readable row's text, its stored vector
    measured, while that row's status is served, and no candidate while it is not.
    Fails when the set the legs rank picks the head version's row by every row of it:
    the hidden row orders first, so the vector leg looks for the hidden text's vector and
    ranks the key by its words alone, and a readable row in a status the search does not
    serve is ranked, taking a place in each leg's order."""
    other = "superseded" if readable_status == "active" else "active"
    (answer, counted), (answer_without, counted_without) = await _both(
        clickhouse,
        (_readable(way, status=readable_status),),
        (_hidden(way, status=other),),
        world_time=False,
    )
    assert _hits(answer_without) == (_SERVED if readable_status == "active" else _WITHOUT_M)
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("shape", ["after_the_time_asked", "of_the_head_version"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_delete_that_does_not_decide_changes_no_hit(
    clickhouse: Any, way: str, shape: str
) -> None:
    """A key the reader reads, with a hidden delete in the other name after the time
    asked or as a row of the readable head version then, is a hit as in the namespace
    without that delete, and the answer and the statements the request counts are that
    namespace's. Fails when the set the legs rank takes the key's newest delete from
    every version: the hidden delete lies at or above the head, so the key is left out
    as one deleted since."""
    at = _LATER if shape == "after_the_time_asked" else _WRITTEN
    (answer, counted), (answer_without, counted_without) = await _both(
        clickhouse,
        (_readable(way),),
        (_hidden(way, at=at, deleted=True),),
        world_time=False,
    )
    assert _hits(answer_without) == _SERVED
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_version_that_starts_after_the_world_time_changes_no_hit(
    clickhouse: Any, way: str
) -> None:
    """About a world time, a key whose head at the time asked is hidden and stated to hold
    from after the world time, above a version the reader reads that holds then, is a hit
    with that version, as in the namespace without the hidden version, and the answer
    and the statements the request counts are that namespace's. Fails when the set the
    legs rank takes the head from every version: the head is the hidden one, neither
    leg finds a row of it the reader may read, and the key is no hit."""
    (answer, counted), (answer_without, counted_without) = await _both(
        clickhouse,
        (_readable(way),),
        (_hidden(way, at=_BETWEEN, valid_at=_LATER),),
        world_time=True,
    )
    assert _hits(answer_without) == _SERVED
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_whose_hidden_version_decides_answers_as_one_never_held(
    clickhouse: Any, way: str, world_time: bool, deleted: bool
) -> None:
    """A key whose head at the time asked is a hidden version, or a hidden delete, above
    one the reader reads, about the record alone or about a world time the head starts
    by, is no hit and takes no place among the candidates: the answer and the statements
    the request counts, with their parameters, are those of a namespace that never held
    the key. Fails when the set the legs rank names the key for its readable version: the
    legs rank it, and the guards read its versions and drop it."""
    versions = (_readable(way), _hidden(way, at=_BETWEEN, deleted=deleted))
    answer, counted = await _search(clickhouse, versions, _heads(versions), world_time=world_time)
    answer_without, counted_without = await _search(clickhouse, (), (), world_time=world_time)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_consolidation_after_the_time_asked_changes_no_hit(
    clickhouse: Any, way: str
) -> None:
    """A key the reader reads, with a hidden version after the time asked that a
    consolidation wrote, is a hit as in the namespace without that version, and the
    answer and the statements the request counts are that namespace's: the guards judge
    a key by its versions at or before the time asked. Fails when the set the legs rank
    leaves out a key that carried the tag `consolidated` in any version, hidden or after
    the time asked."""
    (answer, counted), (answer_without, counted_without) = await _both(
        clickhouse,
        (_readable(way),),
        (_hidden(way, at=_LATER, tags=("consolidated",)),),
        world_time=False,
    )
    assert _hits(answer_without) == _SERVED
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_readable_head_that_starts_after_the_world_time_changes_no_hit(
    clickhouse: Any, way: str
) -> None:
    """About a world time, a key whose head at the time asked is a version the reader
    reads stated to hold from after the world time, above a hidden version that holds
    then, answers and counts as in the namespace without the hidden version: no hit, with
    the statements the request counts and their parameters. The set ranks the key, as
    the reader may read a live version of it, and the guards drop it, as the version that
    decides is hidden."""
    (answer, counted), (answer_without, counted_without) = await _both(
        clickhouse,
        (_readable(way, at=_BETWEEN, valid_at=_LATER),),
        (_hidden(way),),
        world_time=True,
    )
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize(
    "marked",
    [
        {"at": _LATER, "sensitivity": "high"},
        {"at": _LATER, "redaction": ANONYMIZED_REASON},
        {"tags": ("consolidated",)},
    ],
    ids=["high", "anonymized", "consolidated"],
)
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_version_that_may_only_leave_a_key_out_does(
    clickhouse: Any, way: str, marked: dict[str, Any]
) -> None:
    """A key the reader reads, with a hidden version that is `high` or that an expiry
    anonymized, after the time asked, or one a consolidation wrote below the readable
    head, is no hit and takes no place among the candidates: the answer and the
    statements the request counts, with their parameters, are those of a namespace that
    never held the key. Pins the choice to judge those three over hidden versions too,
    each of which only leaves a key out: the guards drop a key `high` in any version and
    one a consolidation wrote at or before the time asked, and a read by key withholds
    the text an expiry anonymized."""
    versions = (_readable(way, at=_BETWEEN), _hidden(way, **marked))
    answer, counted = await _search(clickhouse, versions, _heads(versions), world_time=False)
    answer_without, counted_without = await _search(clickhouse, (), (), world_time=False)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_readable_consolidation_after_the_time_asked_leaves_the_key_out(
    clickhouse: Any, way: str
) -> None:
    """Under the reader's label scope a key whose version after the time asked, one the
    reader reads, a consolidation wrote is no hit and takes no place among the
    candidates: the answer and the statements the request counts, with their parameters,
    are those of a namespace that never held the key, as a summary may quote rows removed
    since. Fails when the set counts a consolidation after the bound only where it is
    hidden, or not at all."""
    versions = (_readable(way), _readable(way, at=_LATER, tags=("consolidated",)))
    answer, counted = await _search(clickhouse, versions, _heads(versions), world_time=False)
    answer_without, counted_without = await _search(clickhouse, (), (), world_time=False)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_search_about_a_world_time_before_1970_answers_as_without_the_hidden_head(
    clickhouse: Any, way: str
) -> None:
    """About a world time before 1970, which no stored start is at or before, a key whose
    head at the time asked is hidden, above a version the reader reads, is ranked for that
    version, as any live version the reader reads may decide then, and answers and counts
    as in a namespace without the hidden head. Fails when the set binds the world time as
    an unsigned second: ClickHouse refuses the negative value."""
    world = datetime(1960, 1, 1, tzinfo=UTC)
    versions = (_readable(way), _hidden(way, at=_BETWEEN))
    answer, counted = await _search(
        clickhouse, versions, _heads(versions), world_time=True, world=world
    )
    held = (_readable(way),)
    answer_without, counted_without = await _search(
        clickhouse, held, _heads(held), world_time=True, world=world
    )
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_search_about_a_world_time_after_2106_judges_the_head(
    clickhouse: Any, way: str
) -> None:
    """About a world time past the end of a DateTime column, which every stored start is
    at or before, a key whose head at the time asked is hidden, above a version the
    reader reads, is left out as the head decides: the answer and the statements the
    request counts, with their parameters, are those of a namespace that never held the
    key. Fails when the set binds the world time's seconds as they are: the value wraps
    to January 1970, no head starts by it, and the set ranks the key for the readable
    version below."""
    # Its seconds as an unsigned 32-bit number wrap to January 1970.
    world = datetime(2106, 3, 1, tzinfo=UTC)
    versions = (_readable(way), _hidden(way, at=_BETWEEN))
    answer, counted = await _search(
        clickhouse, versions, _heads(versions), world_time=True, world=world
    )
    answer_without, counted_without = await _search(
        clickhouse, (), (), world_time=True, world=world
    )
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


# When the readable head today of a key whose history is behind was written, and when a
# head that expires is past its expiry: after `_LATER`, before `_NOW`.
_TODAY = datetime(2026, 1, 20, tzinfo=UTC)
# The retention window of a case that asks for one: it has passed no life first written
# at `_WRITTEN`, and has passed one first written at `_LONG_AGO`.
_WINDOW_DAYS = 365
_LONG_AGO = datetime(2024, 12, 1, tzinfo=UTC)
# The shapes of the readable head today of the key `m`, each with the gap the head check
# counts it in: a newer version the history lacks; the version the history holds, past
# its own expiry, or of a life the window has passed; a delete the history lacks, past
# its own expiry.
_HEAD_CHECKS = {
    "pending": "pending",
    "expired": "retention_window",
    "aged": "retention_window",
    "deleted": "retention_window",
}


def _gap(answer: Any, reason: str) -> int | None:
    """The count `answer`'s coverage puts on the memory gap `reason`; None for no count."""
    for gap in answer["coverage"]["gaps"]:
        if gap["kind"] == "memory" and gap["reason"] == reason:
            return gap["count"]
    return None


def _answered_first(
    monkeypatch: pytest.MonkeyPatch, way: str, check: str, **fields: Any
) -> tuple[_Version, _Version]:
    """A version of `m` the reader reads, with `fields`, and the readable head of `m`
    today of the shape `check` (`_HEAD_CHECKS`). A shape the retention window removes
    puts the window in force."""
    today = "harbor crane mike, today"
    if check == "pending":
        readable = _readable(way, **fields)
        return readable, _readable(way, at=_TODAY, text=today)
    monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
    if check == "deleted":
        readable = _readable(way, **fields)
        return readable, _readable(way, at=_TODAY, text=today, deleted=True, expires_at=_TODAY)
    aged = {"first_write": _LONG_AGO} if check == "aged" else {"expires_at": _TODAY}
    readable = _readable(way, **aged, **fields)
    return readable, readable


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("check", _HEAD_CHECKS)
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_deciding_version_leaves_the_head_check_of_the_readable_head_today(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    way: str,
    check: str,
    world_time: bool,
    deleted: bool,
) -> None:
    """A key whose head at the time asked is a hidden version, or a hidden delete, above
    one the reader reads, and whose readable head today the history lacks or the
    retention window removes (past its own expiry, of a life the window has passed, or a
    delete past its own expiry), is counted in that gap as in the namespace without the
    hidden version, about the record alone and about a world time the head starts by: the
    head check answers for a key before the label check, from the readable head today.
    The answer and the statements the request counts, with their parameters, are that
    namespace's. Fails when the set the legs rank leaves the key out for its hidden
    deciding version: the namespace without it ranks the key for its readable version,
    and the head check counts it. The life's shape fails when the set tests the window on
    another column than the head's first write, and the delete's when it tests live heads
    alone."""
    readable, today = _answered_first(monkeypatch, way, check)
    hidden = _hidden(way, at=_BETWEEN, deleted=deleted)
    answer, counted = await _search(
        clickhouse, (readable, hidden), (today, hidden), world_time=world_time
    )
    answer_without, counted_without = await _search(
        clickhouse, (readable,), (today,), world_time=world_time
    )
    assert _hits(answer_without) == _WITHOUT_M
    assert _gap(answer_without, _HEAD_CHECKS[check]) == 1
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize(
    "marked",
    [
        {"at": _LATER, "sensitivity": "high"},
        {"at": _LATER, "redaction": ANONYMIZED_REASON},
        {"tags": ("consolidated",)},
    ],
    ids=["high", "anonymized", "consolidated"],
)
@pytest.mark.parametrize("check", ["pending", "expired"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_version_that_may_only_leave_a_key_out_leaves_the_head_check(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    way: str,
    check: str,
    marked: dict[str, Any],
) -> None:
    """A key the reader reads, with a hidden version that is `high` or that an expiry
    anonymized, after the time asked, or one a consolidation wrote below the readable
    head, and whose readable head today the history lacks or the retention window
    removes, is counted in that gap as in the namespace without the hidden version: the
    head check answers before the guards that drop such a key. The answer and the
    statements the request counts, with their parameters, are that namespace's. Fails
    when the set the legs rank leaves the key out for the hidden version whatever the
    readable head today is."""
    readable, today = _answered_first(monkeypatch, way, check, at=_BETWEEN)
    hidden = _hidden(way, **marked)
    answer, counted = await _search(
        clickhouse, (readable, hidden), (today, hidden), world_time=False
    )
    answer_without, counted_without = await _search(
        clickhouse, (readable,), (today,), world_time=False
    )
    assert _hits(answer_without) == _WITHOUT_M
    assert _gap(answer_without, _HEAD_CHECKS[check]) == 1
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("check", ["pending", "expired"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hidden_head_today_leaves_a_key_whose_hidden_version_decides_out(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, check: str
) -> None:
    """A key whose head at the time asked is a hidden version above one the reader reads,
    whose readable head today the history holds and the window keeps, and whose hidden
    head today the history lacks or the window removes, is no hit and takes no place
    among the candidates: the answer and the statements the request counts, with their
    parameters, are those of a namespace that never held the key. The head check reads
    the readable head today alone."""
    readable = _readable(way)
    if check == "pending":
        hidden = _hidden(way, at=_BETWEEN)
        today = _hidden(way, at=_TODAY, text="harbor crane mike, kept today")
    else:
        monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
        hidden = today = _hidden(way, at=_BETWEEN, expires_at=_TODAY)
    answer, counted = await _search(
        clickhouse, (readable, hidden), (readable, today), world_time=False
    )
    answer_without, counted_without = await _search(clickhouse, (), (), world_time=False)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without
