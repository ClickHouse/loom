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
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import label_scope, pg, request_work
from server.core.past_time import record_bound_ns, resolve_instants
from server.memory.api.models_crud import MemoryListInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import past_time as reads
from server.memory.app import past_time_list
from server.memory.app.search import past_time as search
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.settings import settings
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
    its tags, the reason it was redacted at its record time ('' for none), and when it
    expires."""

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
        f" {_at(_WRITTEN)}, {_at(v.at)}, '{uuid.uuid5(uuid.NAMESPACE_URL, v.key)}',"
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


async def _list(
    clickhouse: Any, history: tuple[_Version, ...], heads: tuple[_Version, ...], *, world_time: bool
) -> Any:
    """The one page of `memory.list` at the time asked, about the record alone or about
    that time as a world time too, over a namespace whose history holds `history` and
    whose heads today are `heads`."""
    clickhouse(_setup(history, heads))
    times = {"known_as_of": _ASKED} | ({"as_of": _ASKED} if world_time else {})
    input = MemoryListInput(org=ORG, namespace=NS, agent="a", limit=10, **times)
    asked = past_time_list.asked(input)
    assert asked is not None
    with request_work.http_owner({}):
        out = await past_time_list.list_at(input, *asked)
    assert out.next_cursor is None
    return out.model_dump()


async def _read_key(
    clickhouse: Any, history: tuple[_Version, ...], heads: tuple[_Version, ...], *, world_time: bool
) -> Any:
    """What a read of the key `m` at the time asked, about the record alone or about that
    time as a world time too, answers with its coverage, over a namespace whose history
    holds `history` and whose heads today are `heads`."""
    clickhouse(_setup(history, heads))
    instants = resolve_instants(known_as_of=_ASKED, as_of=_ASKED if world_time else None, now=_NOW)
    assert instants is not None
    with request_work.http_owner({}):
        read = await reads.read_keys(ORG, NS, ("a", "-", "-"), ["m"], instants)
    answer = read.answers["m"]
    return answer.verdict, sorted(answer.gaps), read.coverage.model_dump()


def _window_count(coverage: Any) -> int | None:
    """How many answers the coverage counts as removed by the retention window."""
    gaps = [gap for gap in coverage["gaps"] if gap["reason"] == "retention_window"]
    return gaps[0]["count"] if gaps else None


async def _three_reads(
    clickhouse: Any,
    both: tuple[_Version, ...],
    held: tuple[_Version, ...],
    *,
    world_time: bool,
) -> list[tuple[Any, Any, Any]]:
    """A read of the key `m`, the search and the list, over a namespace whose history
    holds `both` and over one whose history holds `held`, each with its heads today
    (`_heads`)."""
    runs = []
    for versions in (both, held):
        heads = _heads(versions)
        runs.append(
            (
                await _read_key(clickhouse, versions, heads, world_time=world_time),
                (await _search(clickhouse, versions, heads, world_time=world_time))[0],
                await _list(clickhouse, versions, heads, world_time=world_time),
            )
        )
    return runs


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_hidden_at_the_time_asked_whose_deleted_head_the_window_removes_answers_alike(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool
) -> None:
    """A key whose version at the time asked is hidden, above one the reader reads, and
    whose head today is a delete the reader reads that the retention window removes,
    answers on each read as in the namespace without the hidden version, and the list
    counts what a read of the key answers: the read by key answers `not_retained`, since
    the head check judges the window before the delete, the list counts the key once as
    `retention_window`, and the search leaves it out as a key deleted since. Fails when
    the list's statement that reads the heads leaves out every deleted head: the list
    counts no gap for the key, where the namespace without the hidden version counts it
    and a read of the key answers `not_retained`."""
    monkeypatch.setattr(settings, "retention_memory_days", 3650)
    readable = _Version(NS, "m", SHARED, _READABLE_TEXT, 0.2)
    # The key's head today: a delete past its own expiry, which the window removes.
    delete = replace(readable, at=_LATER, deleted=True, expires_at=_LATER + timedelta(days=1))
    held = (readable, delete)
    both = (readable, _hidden(way, at=_BETWEEN), delete)
    runs = await _three_reads(clickhouse, both, held, world_time=world_time)
    (key, answer, page), (key_without, answer_without, page_without) = runs
    assert key_without[:2] == ("not_retained", ["retention_window"])
    assert key == key_without
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert [e["memory_key"] for e in page_without["entries"]] == ["a", "z"]
    assert _window_count(page_without["coverage"]) == 1
    assert _window_count(page["coverage"]) == 1
    assert page == page_without


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("shape", ["deleted", "live"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_hidden_at_the_time_asked_is_judged_by_the_head_a_read_by_key_serves(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, shape: str, world_time: bool
) -> None:
    """A key whose version at the time asked is hidden, above one the reader reads, with
    two heads today the reader reads, a live one in the shadow that the reader's own
    later write left and one in the namespace that the retention window removes, counts
    in no gap. The namespace's head is the delete that write's supersession left there
    (`deleted`), or a live version past its own expiry (`live`). A read by key judges the
    shadow's live head, which it serves and the window keeps, and answers as for a key
    that never existed; the namespace without the hidden version lists the key; and the
    search counts the key in neither. Fails when the list's statement that reads the
    heads judges every head of the key the reader reads: the namespace's head passes the
    window test, and the list counts the key as `retention_window` where no read of it
    answers `not_retained`."""
    monkeypatch.setattr(settings, "retention_memory_days", 3650)
    readable = _Version(NS, "m", SHARED, _READABLE_TEXT, 0.2)
    expiring = replace(readable, at=_LATER, expires_at=_LATER + timedelta(days=1))
    mine = _Version(
        SHADOW, "m", MINE, "harbor crane mike, mine", 0.2, at=_LATER + timedelta(hours=1)
    )
    later: tuple[_Version, ...] = (expiring, mine)
    if shape == "deleted":
        # The supersession's delete carries the expiry of the version it ends.
        later += (replace(expiring, at=_LATER + timedelta(hours=2), deleted=True),)
    held = (readable, *later)
    both = (readable, _hidden(way, at=_BETWEEN), *later)
    runs = await _three_reads(clickhouse, both, held, world_time=world_time)
    (key, answer, page), (key_without, answer_without, page_without) = runs
    assert (key[1], key_without[1]) == ([], [])
    assert _hits(answer) == _WITHOUT_M
    assert [e["memory_key"] for e in page["entries"]] == ["a", "z"]
    assert [e["memory_key"] for e in page_without["entries"]] == ["a", "m", "z"]
    counted = [_window_count(r["coverage"]) for r in (answer, answer_without, page, page_without)]
    assert counted == [None, None, None, None]
