"""`memory.search` at a past time beside a version the reader's label scope leaves out at
a key it reads.

The set a search at another time ranks (`store.past_time_search.as_of_set`) picks each
key's head at the record bound from the versions the label condition admits, as the
bounds of a read by key and the statement that names a list's keys take them: for a
reader who reads none of the namespace's shadow over the namespace's versions (the
one-name statement), and for a reader of the shadow under each name apart (`_by_name`). A
hidden head that starts after the world time, above a version the reader reads that
holds then, or a hidden delete or consolidation after the bound, then changes neither the
version a hit shows, nor whether the key is a hit, nor what the answer counts. Whether a
version the reader may read decides at the bound is judged over every version under its
name, as a list judges it, so a key whose deciding version is hidden under its only name
answers as one the namespace never held, and one whose readable version is under the
other name answers as in the namespace without the hidden version; about a world time, a
key whose readable head starts after that time is ranked where the reader may read a
live version of it, and the guards drop it when the version that decides is hidden, as
in the namespace without that version. A hidden version that is `high`, one an expiry
anonymized at or above the head, or one a consolidation wrote at or before the bound
leaves the key out. Under the Postgres authority, with its head reads played by the rows of
`loom.memory`, a list names and lists a key whose version at the time asked is another
person's kept version as without it, where that version is the shadow row key's authority
head too, and a search picks the version a read by key serves below such a head, as on
ClickHouse.

Each case runs the whole search on clickhouse-local over two namespaces and compares
the answers and the statements the request counts, with their parameters. No case holds
two rows of one version under one name: they are unmerged rows, which the read of a
ranked key takes one of with `FINAL`."""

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
from server.core.errors import BackendUnavailableError
from server.core.label_scope import LabelScope
from server.core.past_time import record_bound_ns, resolve_instants
from server.memory.api.models_crud import MemoryListInput
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import past_time as reads
from server.memory.app import past_time_list
from server.memory.app.search import past_time as search
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.store import pg_memory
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
from tests.unit.test_past_time_kept_heads_pg import _authority, _revision, _stored

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# When a key is first written, a time after it, the time asked and a time after that.
_WRITTEN, _BETWEEN, _ASKED, _LATER = (datetime(2026, 1, d, tzinfo=UTC) for d in (1, 2, 3, 4))
# When the key's head today was written, and the time the search runs.
_TODAY, _NOW = datetime(2026, 1, 10, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)
# A reader of the namespace who reads none of its shadow and lacks the removal the hidden
# versions carry, whose search takes the set's one-name statement. `READER` reads the
# shadow, and its search takes the statement that judges each name apart.
_ONE_NAME = LabelScope(targets=(NS,), unheld={NS: (REMOVAL,)})
_QUERY = "harbor crane"
# The query's vector; each text's stored vector is nearer it the smaller its second value.
_ASKED_VECTOR = [1.0, 0.0, 0.0]
# The text of the key `m` the reader reads, and of the hidden version beside it.
_READABLE_TEXT = "harbor crane mike, shared"
_HIDDEN_TEXT = "harbor crane mike, kept"


@dataclass(frozen=True, slots=True)
class _Version:
    """One version of a key of agent `a`: its name, label set and removals, its text and
    the second value of its text's stored vector, when it was recorded (or its stamp),
    when it is stated to hold from, whether it is a delete, its status, its sensitivity,
    its tags, the reason it was redacted at its record time ('' for none), when it
    expires (None for never), when its life was first written, when it is stated to
    hold until, and its type."""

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
    created: datetime = _WRITTEN
    valid_to: datetime | None = None
    memory_type: str = "semantic"

    @property
    def sha(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()


def _at(when: datetime | None) -> str:
    return "NULL" if when is None else f"'{when:%Y-%m-%d %H:%M:%S}'"


_ROW_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version,"
    " label_set_id, input_namespaces, reach_removed, created_at, updated_at, memory_id,"
    " valid_at, tombstoned_at, status, content_sha256, sensitivity, tags, redacted_at,"
    " redaction_reason, expires_at, valid_to"
)
_EMBEDDING_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, scope,"
    " content_excerpt, embedding_model, embedding_dim, embedding, version, content_sha256,"
    " label_set_id, reach_removed, tombstoned_at, status, created_at"
)


def _row(v: _Version) -> str:
    set_id, entries = v.label
    return (
        f"('{ORG}', '{v.namespace}', 'a', '-', '-', '{v.key}', '{v.memory_type}', '{v.text}',"
        f" {record_bound_ns(v.at)}, {set_id}, {list(entries)}, {list(v.removed)},"
        f" {_at(v.created)}, {_at(v.at)}, '{uuid.uuid5(uuid.NAMESPACE_URL, v.key)}',"
        f" {_at(v.valid_at)}, {_at(v.at if v.deleted else None)}, '{v.status}', '{v.sha}',"
        f" '{v.sensitivity}', {list(v.tags)}, {_at(v.at if v.redaction else None)},"
        f" '{v.redaction}', {_at(v.expires_at)}, {_at(v.valid_to)})"
    )


def _embedding(v: _Version) -> str:
    set_id, _ = v.label
    return (
        f"('{ORG}', '{v.namespace}', 'a', '-', '-', '{v.key}', '{v.memory_type}', 'private',"
        f" '{v.text}', 'm', 3, [1.0, {v.near}, 0.0], {record_bound_ns(v.at)}, '{v.sha}',"
        f" {set_id}, {list(v.removed)}, {_at(v.at if v.deleted else None)}, '{v.status}',"
        f" {_at(v.created)})"
    )


# Two keys the reader reads, written before the time asked and unchanged since.
_OTHERS = (
    _Version(NS, "a", SHARED, "harbor crane alpha", 0.1),
    _Version(NS, "z", SHARED, "harbor crane zulu", 0.3),
)


def _readable(**fields: Any) -> _Version:
    """A version of `m` the reader reads."""
    fields = {"text": _READABLE_TEXT, "near": 0.2} | fields
    return _Version(NS, "m", SHARED, **fields)


def _hidden(**fields: Any) -> _Version:
    """A version of `m` hidden from the reader, written under the removal it lacks, its
    stored vector the nearest the query."""
    fields = {"text": _HIDDEN_TEXT, "near": 0.05} | fields
    return _Version(NS, "m", SHARED, removed=(REMOVAL,), **fields)


# The head today of the key `m`, one the reader reads with the readable text, so a read
# by key serves the key today and the pick at the time asked alone decides its hit.
_CURRENT = _readable(at=_TODAY)


def _setup(history: tuple[_Version, ...], heads: tuple[_Version, ...]) -> list[str]:
    """The keys `_OTHERS`, and the key `m` whose history holds `history` and whose heads
    today are `heads`, each head with its text's stored vector."""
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


def _heads(history: tuple[_Version, ...]) -> tuple[_Version, ...]:
    """The heads today of the key `m` whose history holds `history`: each name's newest."""
    newest: dict[str, _Version] = {}
    for v in history:
        if v.namespace not in newest or v.at >= newest[v.namespace].at:
            newest[v.namespace] = v
    return tuple(newest.values())


class _Embedder:
    model_name = "m"

    async def embed(self, text: str) -> list[float]:
        return list(_ASKED_VECTOR)


@pytest.fixture
def clickhouse(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Each search runs on clickhouse-local under the ClickHouse authority and the
    reader's label scope, with no erasure unfinished, no deletion to probe and no shared
    copy, on a clock that stands still at `_NOW`: `clickhouse(setup, reader)` installs a
    client over a database `setup` makes, for searches under `reader`'s scope."""
    scope = {"reader": _ONE_NAME}

    async def load(org: str, targets: tuple[str, ...] | None) -> Any:
        return replace(scope["reader"], targets=targets)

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

    def install(setup: list[str], reader: LabelScope) -> Recorded:
        scope["reader"] = reader
        ch = Recorded(tmp_path / f"db-{next(made)}", setup)
        monkeypatch.setattr(reads, "get_client", lambda: ch)
        monkeypatch.setattr(search, "get_client", lambda: ch)
        monkeypatch.setattr(ch_module, "get_client", lambda: ch)
        return ch

    return install


async def _search(
    clickhouse: Any,
    history: tuple[_Version, ...],
    *,
    world_time: bool,
    world: datetime = _ASKED,
    reader: LabelScope = _ONE_NAME,
    current: _Version | None = None,
    heads: tuple[_Version, ...] | None = None,
    stated_dates_only: bool = False,
    include_duplicates: bool = False,
    memory_type: str | None = None,
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """What a search under `reader`'s scope at the time asked, about the record alone or
    about `world` as a world time too, answers over a namespace where the key `m` holds
    the versions `history` and, when that holds a version, the head today `current`
    (`_CURRENT` by default) above them, and the statements the request counted. Given
    `heads`, the history holds `history` alone and the heads today are `heads`, which it
    may lack. With `stated_dates_only` the search serves only versions with a stated
    start, with `include_duplicates` it serves `duplicate` versions too, and with
    `memory_type` it serves that type alone."""
    if heads is None:
        history = (*history, current or _CURRENT) if history else ()
        heads = _heads(history)
    ch = clickhouse(_setup(history, heads), reader)
    times = {"known_as_of": _ASKED} | ({"as_of": world} if world_time else {})
    input = MemorySearchInput(
        org=ORG,
        namespace=NS,
        query=_QUERY,
        stated_dates_only=stated_dates_only,
        include_duplicates=include_duplicates,
        memory_type=memory_type,
        **times,
    )
    instants = search.asked("memory.search", input)
    assert instants is not None
    with request_work.http_owner({}):
        out = await search.search_at(input, instants)
    return out.model_dump(), ch.counted()


def _hits(answer: Any) -> list[tuple[str, str]]:
    return [(hit["memory_key"], hit["content_excerpt"]) for hit in answer["results"]]


async def _both(
    clickhouse: Any,
    held: tuple[_Version, ...],
    hidden: tuple[_Version, ...],
    *,
    world_time: bool,
) -> tuple[tuple[Any, Any], tuple[Any, Any]]:
    """The search over a namespace where the key `m` holds the versions `held` and
    `hidden`, and over one where it holds `held` alone."""
    with_hidden = await _search(clickhouse, (*held, *hidden), world_time=world_time)
    without = await _search(clickhouse, held, world_time=world_time)
    return with_hidden, without


# The hits of a search that serves the key `m` with the version the reader reads, and
# of one that serves no version of it.
_SERVED = [
    ("a", "harbor crane alpha (#a)"),
    ("m", f"{_READABLE_TEXT} (#m)"),
    ("z", "harbor crane zulu (#z)"),
]
_WITHOUT_M = [hit for hit in _SERVED if hit[0] != "m"]


async def test_a_hidden_delete_after_the_time_asked_changes_no_hit(clickhouse: Any) -> None:
    """A key the reader reads, with a hidden delete after the time asked, is a hit as in
    the namespace without that delete, and the answer and the statements the request
    counts are that namespace's. Fails when the set the legs rank takes the key's newest
    delete from every version: the hidden delete lies above the head, so the key is left
    out as one deleted since."""
    (answer, counted), (answer_without, counted_without) = await _both(
        clickhouse,
        (_readable(),),
        (_hidden(at=_LATER, deleted=True),),
        world_time=False,
    )
    assert _hits(answer_without) == _SERVED
    assert answer == answer_without
    assert counted == counted_without


async def test_a_hidden_version_that_starts_after_the_world_time_changes_no_hit(
    clickhouse: Any,
) -> None:
    """About a world time, a key whose head at the time asked is hidden and stated to hold
    from after the world time, above a version the reader reads that holds then, is a hit
    with that version, as in the namespace without the hidden version, and the answer
    and the statements the request counts are that namespace's. Fails when the set the
    legs rank takes the head from every version: the head is the hidden one, neither
    leg finds a row of it the reader may read, and the key is no hit."""
    (answer, counted), (answer_without, counted_without) = await _both(
        clickhouse,
        (_readable(),),
        (_hidden(at=_BETWEEN, valid_at=_LATER),),
        world_time=True,
    )
    assert _hits(answer_without) == _SERVED
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("world_time", [False, True])
async def test_a_key_whose_hidden_version_decides_answers_as_one_never_held(
    clickhouse: Any, world_time: bool, deleted: bool
) -> None:
    """A key whose head at the time asked is a hidden version, or a hidden delete, above
    one the reader reads, about the record alone or about a world time the head starts
    by, is no hit and takes no place among the candidates: the answer and the statements
    the request counts, with their parameters, are those of a namespace that never held
    the key. Fails when the set the legs rank names the key for its readable version: the
    legs rank it, and the guards read its versions and drop it."""
    versions = (_readable(), _hidden(at=_BETWEEN, deleted=deleted))
    answer, counted = await _search(clickhouse, versions, world_time=world_time)
    answer_without, counted_without = await _search(clickhouse, (), world_time=world_time)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


async def test_a_hidden_consolidation_after_the_time_asked_changes_no_hit(
    clickhouse: Any,
) -> None:
    """A key the reader reads, with a hidden version after the time asked that a
    consolidation wrote, is a hit as in the namespace without that version, and the
    answer and the statements the request counts are that namespace's: the guards judge
    a key by its versions at or before the time asked. Fails when the set the legs rank
    leaves out a key that carried the tag `consolidated` in any version, hidden or after
    the time asked."""
    (answer, counted), (answer_without, counted_without) = await _both(
        clickhouse,
        (_readable(),),
        (_hidden(at=_LATER, tags=("consolidated",)),),
        world_time=False,
    )
    assert _hits(answer_without) == _SERVED
    assert answer == answer_without
    assert counted == counted_without


async def test_a_readable_head_that_starts_after_the_world_time_changes_no_hit(
    clickhouse: Any,
) -> None:
    """About a world time, a key whose head at the time asked is a version the reader
    reads stated to hold from after the world time, above a hidden version that holds
    then, answers and counts as in the namespace without the hidden version: no hit, with
    the statements the request counts and their parameters. The set ranks the key, as
    the reader may read a live version of it, and the guards drop it, as the version that
    decides is hidden."""
    (answer, counted), (answer_without, counted_without) = await _both(
        clickhouse,
        (_readable(at=_BETWEEN, valid_at=_LATER),),
        (_hidden(),),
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
async def test_a_hidden_version_that_may_only_leave_a_key_out_does(
    clickhouse: Any, marked: dict[str, Any]
) -> None:
    """A key the reader reads, with a hidden version that is `high` or that an expiry
    anonymized, after the time asked, or one a consolidation wrote below the readable
    head, is no hit and takes no place among the candidates: the answer and the
    statements the request counts, with their parameters, are those of a namespace that
    never held the key. Pins the choice to judge those three over hidden versions too,
    each of which only leaves a key out: the guards drop a key `high` in any version and
    one a consolidation wrote at or before the time asked, and a read by key withholds
    the text an expiry anonymized."""
    versions = (_readable(at=_BETWEEN), _hidden(**marked))
    answer, counted = await _search(clickhouse, versions, world_time=False)
    answer_without, counted_without = await _search(clickhouse, (), world_time=False)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


async def test_a_readable_consolidation_after_the_time_asked_leaves_the_key_out(
    clickhouse: Any,
) -> None:
    """Under the reader's label scope a key whose version after the time asked, one the
    reader reads, a consolidation wrote is no hit and takes no place among the
    candidates: the answer and the statements the request counts, with their parameters,
    are those of a namespace that never held the key, as a summary may quote rows removed
    since. Fails when the set counts a consolidation after the bound only where it is
    hidden, or not at all."""
    versions = (_readable(), _readable(at=_LATER, tags=("consolidated",)))
    answer, counted = await _search(clickhouse, versions, world_time=False)
    answer_without, counted_without = await _search(clickhouse, (), world_time=False)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


async def test_a_search_about_a_world_time_before_1970_answers_as_without_the_hidden_head(
    clickhouse: Any,
) -> None:
    """About a world time before 1970, which no stored start is at or before, a key whose
    head at the time asked is hidden, above a version the reader reads, is ranked for that
    version, as any live version the reader reads may decide then, and answers and counts
    as in a namespace without the hidden head. Fails when the set binds the world time as
    an unsigned second: ClickHouse refuses the negative value."""
    world = datetime(1960, 1, 1, tzinfo=UTC)
    versions = (_readable(), _hidden(at=_BETWEEN))
    answer, counted = await _search(clickhouse, versions, world_time=True, world=world)
    held = (_readable(),)
    answer_without, counted_without = await _search(clickhouse, held, world_time=True, world=world)
    assert answer == answer_without
    assert counted == counted_without


async def test_a_search_about_a_world_time_after_2106_judges_the_head(
    clickhouse: Any,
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
    versions = (_readable(), _hidden(at=_BETWEEN))
    answer, counted = await _search(clickhouse, versions, world_time=True, world=world)
    answer_without, counted_without = await _search(clickhouse, (), world_time=True, world=world)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


# A search under `READER`, who reads the shadow, beside a hidden version in one of two
# ways: kept for another person in the shadow, or written to the namespace under the
# removal. The hidden version is under one name (B) beside that name's head today, a
# version the reader reads, so the name counts; the version the reader reads at the time
# asked is under the other name (A) where the versions are split, and under B beside the
# hidden one where they are under one name.


def _named(way: str, name: str, **fields: Any) -> _Version:
    """A version of `m` the reader reads, under name A or B of `way`: the namespace, or
    the reader's own kept version in the shadow."""
    fields = {"text": _READABLE_TEXT, "near": 0.2} | fields
    in_shadow = (name == "B") == (way == "kept-for-another")
    return (
        _Version(SHADOW, "m", MINE, **fields) if in_shadow else _Version(NS, "m", SHARED, **fields)
    )


def _hidden_in(way: str, **fields: Any) -> _Version:
    """A version of `m` hidden from the reader in `way`, under name B: another person's
    kept version in the shadow, or one written to the namespace under the removal."""
    fields = {"text": _HIDDEN_TEXT, "near": 0.05} | fields
    if way == "kept-for-another":
        return _Version(SHADOW, "m", THEIRS, **fields)
    return _Version(NS, "m", SHARED, removed=(REMOVAL,), **fields)


# The shapes whose answer and statements are those of the namespace without the hidden
# version, by the versions the reader reads, the hidden ones, the world time asked (None
# about the record alone) and the hits of the namespace without the hidden version (none
# before 1970, when no version holds), for each layout they can occur in.
_FIELDS = dict[str, Any]
_UNCHANGED: dict[
    str, tuple[tuple[_FIELDS, ...], tuple[_FIELDS, ...], datetime | None, list[tuple[str, str]]]
] = {
    "hidden-row-of-the-head-version": (({},), ({"status": "superseded"},), None, _SERVED),
    "hidden-row-beside-a-superseded-head": (
        ({"status": "superseded"},),
        ({},),
        None,
        _WITHOUT_M,
    ),
    "hidden-delete-of-the-head-version": (({},), ({"deleted": True},), None, _SERVED),
    "hidden-delete-after-the-time-asked": (
        ({},),
        ({"at": _LATER, "deleted": True},),
        None,
        _SERVED,
    ),
    "hidden-head-starting-after-the-world-time": (
        ({},),
        ({"at": _BETWEEN, "valid_at": _LATER},),
        _ASKED,
        _SERVED,
    ),
    "hidden-consolidation-after-the-time-asked": (
        ({},),
        ({"at": _LATER, "tags": ("consolidated",)},),
        None,
        _SERVED,
    ),
    "readable-head-starting-after-the-world-time": (
        ({"at": _BETWEEN, "valid_at": _LATER},),
        ({},),
        _ASKED,
        _WITHOUT_M,
    ),
    "world-time-before-1970": (({},), ({"at": _BETWEEN},), datetime(1960, 1, 1, tzinfo=UTC), []),
    **{
        f"hidden-{'delete' if deleted else 'version'}-deciding-under-its-name"
        f"{'-about-a-world-time' if world else ''}": (
            ({},),
            ({"at": _BETWEEN, "deleted": deleted},),
            world,
            _SERVED,
        )
        for deleted in (False, True)
        for world in (None, _ASKED)
    },
}
# Under one name two rows of one version are unmerged rows, and under one name a hidden
# version that decides leaves the key unheld (`_NEVER_HELD`).
_SPLIT_ONLY = {
    "hidden-row-of-the-head-version",
    "hidden-row-beside-a-superseded-head",
    "hidden-delete-of-the-head-version",
    *(shape for shape in _UNCHANGED if "deciding-under-its-name" in shape),
}

# The shapes whose answer and statements are those of a namespace that never held the
# key, by the versions the reader reads, the hidden ones and the world time asked.
_NEVER_HELD: dict[str, tuple[tuple[_FIELDS, ...], tuple[_FIELDS, ...], datetime | None]] = {
    "hidden-high-version": (({"at": _BETWEEN},), ({"at": _LATER, "sensitivity": "high"},), None),
    "hidden-anonymized-version": (
        ({"at": _BETWEEN},),
        ({"at": _LATER, "redaction": ANONYMIZED_REASON},),
        None,
    ),
    "hidden-consolidation-below-the-head": (
        ({"at": _BETWEEN},),
        ({"tags": ("consolidated",)},),
        None,
    ),
    "readable-consolidation-after-the-time-asked": (
        ({}, {"at": _LATER, "tags": ("consolidated",)}),
        (),
        None,
    ),
    **{
        f"hidden-{'delete' if deleted else 'version'}-deciding"
        f"{'-about-a-world-time' if world else ''}": (
            ({},),
            ({"at": _BETWEEN, "deleted": deleted},),
            world,
        )
        for deleted in (False, True)
        for world in (None, _ASKED)
    },
    # Its seconds as an unsigned 32-bit number wrap to January 1970.
    "world-time-after-2106": (({},), ({"at": _BETWEEN},), datetime(2106, 3, 1, tzinfo=UTC)),
}
# Where the readable version is under the other name, a read by key serves it whatever
# the hidden version under B decides (`_UNCHANGED`).
_ONE_NAME_ONLY = {
    *(shape for shape in _NEVER_HELD if shape.startswith("hidden-") and "deciding" in shape),
    "world-time-after-2106",
}


async def _shadow_search(
    clickhouse: Any,
    way: str,
    readable: tuple[_Version, ...],
    hidden: tuple[_Version, ...],
    world: datetime | None,
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """What a search under `READER` answers where the key `m` holds the versions
    `readable` and `hidden` and, when it holds any, name B's head today, a version the
    reader reads above them, and the statements the request counted."""
    history = (*readable, *hidden)
    held = (*history, _named(way, "B", at=_TODAY)) if history else ()
    ch = clickhouse(_setup(held, _heads(held)), READER)
    times = {"known_as_of": _ASKED} | ({"as_of": world} if world is not None else {})
    input = MemorySearchInput(org=ORG, namespace=NS, query=_QUERY, **times)
    instants = search.asked("memory.search", input)
    assert instants is not None
    with request_work.http_owner({}):
        out = await search.search_at(input, instants)
    return out.model_dump(), ch.counted()


def _cases(shapes: dict[str, Any], only: set[str], layout_of_only: str) -> list[Any]:
    return [
        pytest.param(layout, shape, id=f"{layout}-{shape}")
        for shape in shapes
        for layout in ("split", "one-name")
        if shape not in only or layout == layout_of_only
    ]


@pytest.mark.parametrize(("layout", "shape"), _cases(_UNCHANGED, _SPLIT_ONLY, "split"))
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_shadow_readers_search_beside_a_hidden_version_answers_as_without_it(
    clickhouse: Any, way: str, layout: str, shape: str
) -> None:
    """A search by a reader of the shadow at a key whose hidden version is under a name
    whose head today the reader reads, with the version the reader reads at the time
    asked under the other name or beside the hidden one, answers and counts as in the
    namespace without the hidden version: the hits, the heads they show and the
    statements the request counts with their parameters. A hidden row of the head
    version under the other name, a hidden delete of it or after the time asked, a hidden
    head starting after the world time, a hidden consolidation after the time asked, a
    hidden version that decides under its name where the readable one is under the other,
    and the world-time shapes below and above the readable head. Fails when that name's
    head, its rows or whether it was consolidated are taken over every version under it:
    the hidden head starting after the world time is the one the legs look for and
    neither finds a row of it the reader may read, and the hidden consolidation after the
    time asked leaves the key out."""
    readable, hidden, world, hits = _UNCHANGED[shape]
    name = "A" if layout == "split" else "B"
    held = tuple(_named(way, name, **fields) for fields in readable)
    hiding = tuple(_hidden_in(way, **fields) for fields in hidden)
    answer, counted = await _shadow_search(clickhouse, way, (*held, *hiding), (), world)
    answer_without, counted_without = await _shadow_search(clickhouse, way, held, (), world)
    assert _hits(answer_without) == hits
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize(("layout", "shape"), _cases(_NEVER_HELD, _ONE_NAME_ONLY, "one-name"))
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_shadow_readers_search_beside_a_hidden_version_answers_as_never_held(
    clickhouse: Any, way: str, layout: str, shape: str
) -> None:
    """A search by a reader of the shadow at a key with a hidden version that is `high`,
    that an expiry anonymized, or that a consolidation wrote below the readable head,
    under a name whose head today the reader reads, or with a readable consolidation
    after the time asked, is no hit and takes no place among the candidates: the answer
    and the statements the request counts are those of a namespace that never held the
    key. So is a key whose hidden version decides under its only name, about the record
    alone, about a world time the head starts by, or about one past the end of a DateTime
    column. Fails when a name's deciding version is not judged, or when the world time's
    seconds past that end are bound as they are, which wraps them to January 1970."""
    readable, hidden, world = _NEVER_HELD[shape]
    name = "A" if layout == "split" else "B"
    held = tuple(_named(way, name, **fields) for fields in readable)
    hiding = tuple(_hidden_in(way, **fields) for fields in hidden)
    answer, counted = await _shadow_search(clickhouse, way, held, hiding, world)
    answer_without, counted_without = await _shadow_search(clickhouse, way, (), (), world)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


# The retention window of a case that asks for one: it has passed no life first written
# at `_WRITTEN`, and has passed one first written at `_LONG_AGO`.
_WINDOW_DAYS = 365
_LONG_AGO = datetime(2024, 12, 1, tzinfo=UTC)
# The shapes of the readable head today of the key `m`, each with the gap the head check
# counts it in: a newer version the history lacks; a newer version the history holds,
# past its own expiry, or of a life the window has passed; a delete the history lacks,
# past its own expiry.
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


# The layouts of the key `m`: its versions under the namespace for a reader who reads no
# shadow, whose search takes the set's one-name statement, the hidden ones under the
# removal; or, for `READER`, who reads the shadow and whose search takes the statement
# that judges each name apart, a version hidden in one of the two ways under the name of
# the versions the reader reads (`_named`'s B).
_LAYOUTS = ("one-name", *HIDDEN)


def _reader(layout: str) -> LabelScope:
    return _ONE_NAME if layout == "one-name" else READER


def _readable_in(layout: str, **fields: Any) -> _Version:
    """A version of `m` the reader of `layout` reads, under the name of its hidden ones."""
    return _readable(**fields) if layout == "one-name" else _named(layout, "B", **fields)


def _hidden_as(layout: str, **fields: Any) -> _Version:
    """A version of `m` hidden from the reader of `layout`."""
    return _hidden(**fields) if layout == "one-name" else _hidden_in(layout, **fields)


def _answered_first(
    monkeypatch: pytest.MonkeyPatch, layout: str, check: str
) -> tuple[tuple[_Version, ...], _Version]:
    """The versions of `m` above the time asked that the history holds, and the readable
    head of `m` today of the shape `check` (`_HEAD_CHECKS`), written at `_TODAY` under the
    name of `layout`'s hidden versions. A shape the retention window removes puts the
    window in force."""
    text = "harbor crane mike, today"
    if check == "pending":
        return (), _readable_in(layout, at=_TODAY, text=text)
    monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
    if check == "deleted":
        return (), _readable_in(layout, at=_TODAY, text=text, deleted=True, expires_at=_TODAY)
    aged = {"created": _LONG_AGO} if check == "aged" else {"expires_at": _TODAY}
    today = _readable_in(layout, at=_TODAY, text=text, **aged)
    return (today,), today


async def _beside_head_today(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
    check: str,
    readable: _Version,
    hidden: _Version,
    *,
    world_time: bool,
) -> tuple[tuple[Any, Any], tuple[Any, Any]]:
    """The search by the reader of `layout` over a namespace where the key `m` holds
    `readable`, `hidden` and the readable head today of the shape `check`, and over one
    where it holds those but `hidden`."""
    above, today = _answered_first(monkeypatch, layout, check)
    reader = _reader(layout)
    with_hidden = await _search(
        clickhouse,
        (readable, hidden, *above),
        world_time=world_time,
        reader=reader,
        heads=(today,),
    )
    without = await _search(
        clickhouse, (readable, *above), world_time=world_time, reader=reader, heads=(today,)
    )
    return with_hidden, without


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("check", _HEAD_CHECKS)
@pytest.mark.parametrize("layout", _LAYOUTS)
async def test_a_hidden_deciding_version_leaves_the_head_check_of_the_readable_head_today(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
    check: str,
    world_time: bool,
    deleted: bool,
) -> None:
    """A key whose head at the time asked is a hidden version, or a hidden delete, above
    one the reader reads under the same name, and whose readable head today under that
    name the history lacks or the retention window removes (past its own expiry, of a
    life the window has passed, or a delete past its own expiry), is counted in that gap
    as in the namespace without the hidden version, about the record alone and about a
    world time the head starts by, for a reader who reads no shadow and for one who reads
    it: the head check answers for a key before the label check, from the readable head
    today. The answer and the statements the request counts, with their parameters, are
    that namespace's. Fails when the set the legs rank leaves the key out for its hidden
    deciding version: the namespace without it ranks the key for its readable version,
    and the head check counts it. The life's shape fails when the set tests the window on
    another column than the head's first write, and the delete's when it tests live heads
    alone."""
    (answer, counted), (answer_without, counted_without) = await _beside_head_today(
        clickhouse,
        monkeypatch,
        layout,
        check,
        _readable_in(layout),
        _hidden_as(layout, at=_BETWEEN, deleted=deleted),
        world_time=world_time,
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
@pytest.mark.parametrize("layout", _LAYOUTS)
async def test_a_hidden_version_that_may_only_leave_a_key_out_leaves_the_head_check(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
    check: str,
    marked: dict[str, Any],
) -> None:
    """A key the reader reads, with a hidden version under the same name that is `high`
    or that an expiry anonymized, after the time asked, or one a consolidation wrote
    below the readable head, and whose readable head today under that name the history
    lacks or the retention window removes, is counted in that gap as in the namespace
    without the hidden version, for a reader who reads no shadow and for one who reads
    it: the head check answers before the guards that drop such a key. The answer and
    the statements the request counts, with their parameters, are that namespace's.
    Fails when the set the legs rank leaves the key out for the hidden version whatever
    the readable head today is."""
    (answer, counted), (answer_without, counted_without) = await _beside_head_today(
        clickhouse,
        monkeypatch,
        layout,
        check,
        _readable_in(layout, at=_BETWEEN),
        _hidden_as(layout, **marked),
        world_time=False,
    )
    assert _hits(answer_without) == _WITHOUT_M
    assert _gap(answer_without, _HEAD_CHECKS[check]) == 1
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("check", ["pending", "expired"])
@pytest.mark.parametrize("layout", _LAYOUTS)
async def test_a_hidden_head_today_leaves_a_key_whose_hidden_version_decides_out(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, layout: str, check: str
) -> None:
    """A key whose head at the time asked is a hidden version above one the reader reads
    under the same name, and whose head today under that name is a hidden version the
    history lacks or the window removes, is no hit and takes no place among the
    candidates, for a reader who reads no shadow and for one who reads it: the answer and
    the statements the request counts, with their parameters, are those of a namespace
    that never held the key. The set's head test reads the readable heads today alone."""
    readable, hidden = _readable_in(layout), _hidden_as(layout, at=_BETWEEN)
    kept = "harbor crane mike, kept"
    if check == "pending":
        history, today = (readable, hidden), _hidden_as(layout, at=_TODAY, text=kept)
    else:
        monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
        today = _hidden_as(layout, at=_TODAY, text=kept, expires_at=_TODAY)
        history = (readable, hidden, today)
    reader = _reader(layout)
    answer, counted = await _search(
        clickhouse, history, world_time=False, reader=reader, heads=(today,)
    )
    answer_without, counted_without = await _search(clickhouse, (), world_time=False, reader=reader)
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("way", HIDDEN)
async def test_each_names_readable_head_today_is_judged_against_that_names_versions(
    clickhouse: Any, way: str
) -> None:
    """A key whose head at the time asked under name B is a hidden version above one the
    reader reads, whose readable head today under B the history lacks, and whose name A
    holds a readable version newer than that head, in the history and as A's head today,
    is counted `pending` as in the namespace without the hidden version: the head check
    judges each name's head against that name's history (`judge_names`). The answer and
    the statements the request counts, with their parameters, are that namespace's. Fails
    when the set compares a name's head today with the newest readable version of either
    name, which A's version is."""
    today = _named(way, "B", at=_TODAY, text="harbor crane mike, today")
    other = _named(way, "A", at=_TODAY + timedelta(days=1), text="harbor crane mike, other")
    readable, hidden = _named(way, "B"), _hidden_in(way, at=_BETWEEN)
    heads = (today, other)
    answer, counted = await _search(
        clickhouse, (readable, hidden, other), world_time=False, reader=READER, heads=heads
    )
    answer_without, counted_without = await _search(
        clickhouse, (readable, other), world_time=False, reader=READER, heads=heads
    )
    assert _hits(answer_without) == _WITHOUT_M
    assert _gap(answer_without, "pending") == 1
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_the_names_read_today_keep_carries_their_head(
    clickhouse: Any, way: str
) -> None:
    """A key whose name B holds a readable version at the time asked, newer than name A's,
    below a hidden version after that time which is B's newest, is a hit with A's version
    for a reader who reads the shadow: a read by key leaves out a name whose head today
    the reader may not read, and where the names whose newest version the reader may read
    keep the key, the set carries their head, though the versions the reader may read
    alone keep it too. Fails when the set carries the head of the versions the reader may
    read alone, B's, whose text the read serves none of."""
    older = _named(way, "A")
    newer = _named(way, "B", at=_BETWEEN, text="harbor crane mike, newer", near=0.15)
    hidden = _hidden_in(way, at=_LATER)
    answer, _ = await _search(
        clickhouse, (older, newer, hidden), world_time=False, reader=READER, heads=(older, hidden)
    )
    assert _hits(answer) == _SERVED


# Another person's kept set in the shadow, which the reader does not read: each statement
# leaves its versions out, as ones never written (`label_scope.unkept_and`), and the head
# of a row key one of them is stored over is taken from its history below it.
_KEPT_FOR_P = (4, ("user:p#kept",))
_KEEPS_FOR_P = replace(READER, kept={SHADOW: frozenset({MINE[0], _KEPT_FOR_P[0]})})


@pytest.mark.parametrize("stored", ["readable", "kept"])
async def test_a_head_taken_below_a_kept_version_is_judged_as_the_guards_take_it(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """For a reader of the shadow, a key whose readable version in the shadow at the time
    asked lies below a hidden version that decides then, and whose readable head today
    there is one the retention window removes, is counted `retention_window` as in the
    namespace without the hidden version, also where another person's kept version is
    stored over that head: the guards take that name's head from its history below the
    kept version (`store.past_time._heads_taken`), and the set takes it alike. Fails when
    the set reads the stored heads alone, which leaves such a key no head under that name
    and out of the set, where the namespace without the hidden version counts it."""
    monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
    way = "kept-for-another"
    readable, hidden = _named(way, "B"), _hidden_in(way, at=_BETWEEN)
    today = _named(way, "B", at=_TODAY, text="harbor crane mike, today", expires_at=_TODAY)
    kept = _Version(
        SHADOW, "m", _KEPT_FOR_P, "harbor crane mike, kept", 0.3, at=_TODAY + timedelta(hours=1)
    )
    above, head = ((today, kept), kept) if stored == "kept" else ((today,), today)
    answer, counted = await _search(
        clickhouse,
        (readable, hidden, *above),
        world_time=False,
        reader=_KEEPS_FOR_P,
        heads=(head,),
    )
    answer_without, counted_without = await _search(
        clickhouse, (readable, *above), world_time=False, reader=_KEEPS_FOR_P, heads=(head,)
    )
    assert _hits(answer_without) == _WITHOUT_M
    assert _gap(answer_without, "retention_window") == 1
    assert answer == answer_without
    assert counted == counted_without


# When a head that falls due after a search starts at `_NOW` passes its own expiry, and the
# horizon of the search's set under a leg deadline of at most 30 s: the second the set
# tests the retention window at, 30 s after the start at least (`_HORIZON_FLOOR_S`).
_FALLS_DUE, _HORIZON = _NOW + timedelta(seconds=5), _NOW + timedelta(seconds=30)
_PAST_HORIZON = _HORIZON + timedelta(seconds=1)
# The read class's deadline and the caller-shaped ceiling, with the margin past the start
# at which the set tests the window: a leg deadline of 30 s from either or both, none, a
# short one under the floor, and a long one above it from either setting alone.
_DEADLINES = pytest.mark.parametrize(
    ("read_s", "ceiling_s", "margin_s"),
    [
        (30.0, 30.0, 30),
        (30.0, 0.0, 30),
        (0.0, 30.0, 30),
        (0.0, 0.0, 30),
        (5.0, 0.0, 30),
        (60.0, 0.0, 60),
        (0.0, 60.0, 60),
    ],
    ids=["both", "read-class", "ceiling", "none", "short", "long-read-class", "long-ceiling"],
)


def _guards_read_at(
    monkeypatch: pytest.MonkeyPatch,
    at: datetime,
    *,
    read_s: float = 30.0,
    ceiling_s: float = 30.0,
    window_days: int = _WINDOW_DAYS,
) -> None:
    """Put a retention window of `window_days` in force (none for 0), the read class's
    deadline at `read_s` and the caller-shaped ceiling at `ceiling_s`, and the guards'
    instant at `at`."""
    monkeypatch.setattr(reads.settings, "retention_memory_days", window_days)
    monkeypatch.setattr(reads.settings, "ch_timeout_read_s", read_s)
    monkeypatch.setattr(reads.settings, "ch_caller_shaped_max_execution_s", ceiling_s)
    monkeypatch.setattr(reads, "utc_now", lambda: at)


@_DEADLINES
@pytest.mark.parametrize("layout", _LAYOUTS)
async def test_a_readable_head_due_before_the_guards_read_is_counted_as_without_the_hidden_one(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
    read_s: float,
    ceiling_s: float,
    margin_s: int,
) -> None:
    """A key whose head at the time asked is a hidden version above one the reader reads,
    and whose readable head today passes its own expiry after the search starts and
    before its guards read at the set's horizon, is counted `retention_window` as in the
    namespace without the hidden version, for a reader who reads no shadow and for one who
    reads it, whichever setting bounds a leg: the guards judge at their own instant, and
    the set tests the window at the start plus the leg deadline, 30 s at least. The answer
    and the statements the request counts are that namespace's. Fails when the set tests
    the window at the search's start, which leaves the key out; when the guards judge at
    that start, which serves the readable version without the hidden one; when they refuse
    at the horizon itself; or when the margin is the leg deadline alone (none or 5 s), the
    floor alone, or one setting's deadline alone (a 60 s deadline from the other)."""
    at = _NOW + timedelta(seconds=margin_s)
    _guards_read_at(monkeypatch, at, read_s=read_s, ceiling_s=ceiling_s)
    text = "harbor crane mike, today"
    today = _readable_in(layout, at=_TODAY, text=text, expires_at=_FALLS_DUE)
    readable, hidden = _readable_in(layout), _hidden_as(layout, at=_BETWEEN)
    reader = _reader(layout)
    answer, counted = await _search(
        clickhouse, (readable, hidden, today), world_time=False, reader=reader, heads=(today,)
    )
    answer_without, counted_without = await _search(
        clickhouse, (readable, today), world_time=False, reader=reader, heads=(today,)
    )
    assert _hits(answer_without) == _WITHOUT_M
    assert _gap(answer_without, "retention_window") == 1
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize(
    ("read_s", "ceiling_s"), [(30.0, 30.0), (0.0, 0.0)], ids=["deadline", "no-deadline"]
)
@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "readable"])
@pytest.mark.parametrize("layout", _LAYOUTS)
async def test_a_search_whose_guards_read_past_its_horizon_is_refused(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    layout: str,
    hidden: bool,
    read_s: float,
    ceiling_s: float,
) -> None:
    """With the retention window in force, a search by a reader whose labels can leave a
    version out, whose guards read a second past the set's horizon (the start plus 30 s,
    with a 30 s leg deadline or none), serves nothing and is refused with the retryable
    `search_outlived_horizon`, whether or not the namespace holds a hidden version: the
    refusal depends on the time, the reader's labels and the window alone. The readable
    head today passes its own expiry at the guards' second, after the horizon, so without
    the refusal the set with the hidden version leaves the key out and counts no gap for
    it, where the namespace without it counts the key `retention_window`. Fails when the
    guards answer past the horizon."""
    _guards_read_at(monkeypatch, _PAST_HORIZON, read_s=read_s, ceiling_s=ceiling_s)
    text = "harbor crane mike, today"
    today = _readable_in(layout, at=_TODAY, text=text, expires_at=_PAST_HORIZON)
    held = (_readable_in(layout), *([_hidden_as(layout, at=_BETWEEN)] if hidden else []))
    with pytest.raises(BackendUnavailableError) as refused:
        await _search(
            clickhouse, (*held, today), world_time=False, reader=_reader(layout), heads=(today,)
        )
    assert refused.value.extra["reason"] == "search_outlived_horizon"
    assert refused.value.extra["retryable"] is True
    assert refused.value.extra["retry_after_s"] == 1


@pytest.mark.parametrize("layout", _LAYOUTS)
async def test_a_search_past_its_horizon_with_no_window_in_force_answers(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, layout: str
) -> None:
    """With no retention window in force, a search by a reader whose labels can leave a
    version out answers though its guards read past the set's horizon, as the namespace
    without the hidden version does: no head falls due as time passes. Fails when the
    search is refused past its horizon with no window."""
    _guards_read_at(monkeypatch, _PAST_HORIZON, window_days=0)
    today = _readable_in(layout, at=_TODAY, text="harbor crane mike, today")
    readable, hidden = _readable_in(layout), _hidden_as(layout, at=_BETWEEN)
    reader = _reader(layout)
    answer, counted = await _search(
        clickhouse, (readable, hidden), world_time=False, reader=reader, heads=(today,)
    )
    answer_without, counted_without = await _search(
        clickhouse, (readable,), world_time=False, reader=reader, heads=(today,)
    )
    assert _hits(answer_without) == _WITHOUT_M
    assert _gap(answer_without, "pending") == 1
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize(
    ("read_s", "ceiling_s"), [(30.0, 30.0), (0.0, 0.0)], ids=["deadline", "no-deadline"]
)
async def test_a_head_due_before_the_guards_read_is_not_served(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, read_s: float, ceiling_s: float
) -> None:
    """For a reader with nothing to leave out, whose set reads no heads today, a key whose
    head passes its own expiry after the search starts and before its guards read is no
    hit and counts `retention_window`, and the search answers though the guards read past
    the horizon the set of a reader with something to leave out has, with the window in
    force. Fails when the guards judge at the search's start, where the head has not
    passed its expiry, or when they refuse a reader with nothing to leave out."""
    _guards_read_at(monkeypatch, _PAST_HORIZON, read_s=read_s, ceiling_s=ceiling_s)
    today = _readable(at=_TODAY, text="harbor crane mike, today", expires_at=_FALLS_DUE)
    answer, _ = await _search(
        clickhouse,
        (_readable(), today),
        world_time=False,
        reader=LabelScope(targets=(NS,)),
        heads=(today,),
    )
    assert _hits(answer) == _WITHOUT_M
    assert _gap(answer, "retention_window") == 1


async def _read_by_key(
    clickhouse: Any,
    history: tuple[_Version, ...],
    heads: tuple[_Version, ...],
    reader: LabelScope,
    *,
    world_time: bool,
    stated_dates_only: bool = False,
) -> tuple[str, list[str], str | None]:
    """What a read of the key `m` under `reader`'s scope at the time asked answers where
    it holds the versions `history` and the heads today `heads`: its verdict, its gaps and
    the text it serves. With `stated_dates_only` the read serves only versions with a
    stated start."""
    clickhouse(_setup(history, heads), reader)
    world = _ASKED if world_time else None
    instants = resolve_instants(known_as_of=_ASKED, as_of=world, now=_NOW)
    assert instants is not None
    with request_work.http_owner({}):
        read = await reads.read_keys(
            ORG, NS, ("a", "-", "-"), ["m"], instants, stated_dates_only=stated_dates_only
        )
    answer = read.answers["m"]
    return answer.verdict, sorted(answer.gaps), None if answer.row is None else answer.row.value


# The reader's own version of `m` in the shadow, and the namespace's version above it, both
# at or before the time asked: each is its name's head today, and the namespace's passes
# its own expiry after the time asked, before the search runs.
_MINE = _Version(SHADOW, "m", MINE, "harbor crane mike, mine", 0.2)
_EXPIRED = _readable(at=_BETWEEN, expires_at=_LATER)
# A time before either, for a hidden version below both.
_EARLIER = _WRITTEN - timedelta(hours=12)


@pytest.mark.parametrize("window", [True, False], ids=["window", "no-window"])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_hit_shows_the_name_a_read_by_key_serves_beside_a_head_the_window_removes(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool, window: bool
) -> None:
    """A key held under the namespace and under the shadow at the time asked, whose
    namespace head today has passed its own expiry, is a hit for a reader of the shadow
    with the version a read of it by key serves: under a retention window the head check
    removes the namespace's head, so the read serves the shadow's version though the
    namespace's is newer, and with no window it serves the namespace's. The answer and
    the statements the request counts, with their parameters, are those of the namespace
    without a hidden version below both. Fails when the set ranks the key by the newest
    version of either name whatever the head check answers for that name's head today:
    the legs then rank the namespace's text, which the guards do not serve, and the key
    is no hit and counts in no gap."""
    if window:
        monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
    history = (_MINE, _EXPIRED)
    hidden = _hidden_in(way, at=_EARLIER, created=_EARLIER)
    served = _MINE if window else _EXPIRED
    key = await _read_by_key(clickhouse, history, history, READER, world_time=world_time)
    assert key == ("value", [], served.text)
    answer, counted = await _search(
        clickhouse, (hidden, *history), world_time=world_time, reader=READER, heads=history
    )
    answer_without, counted_without = await _search(
        clickhouse, history, world_time=world_time, reader=READER, heads=history
    )
    assert _hits(answer_without) == [_SERVED[0], ("m", f"{served.text} (#m)"), _SERVED[2]]
    assert answer == answer_without
    assert counted == counted_without


# Half a day after the key is first written: after the reader's own version of `m`,
# before the namespace's version and the time asked.
_HALF_A_DAY_IN = _WRITTEN + timedelta(hours=12)


@pytest.mark.parametrize(
    ("check", "verdict"), [("expired", "not_retained"), ("pending", "pending")]
)
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_name_deleted_by_the_time_asked_leaves_the_key_to_the_other_names_head(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    way: str,
    world_time: bool,
    check: str,
    verdict: str,
) -> None:
    """A key whose shadow version a delete ended before the time asked, that delete its
    head today, and whose namespace version at the time asked has a head today the
    retention window removes (`expired`, past its own expiry) or the history lacks
    (`pending`, a newer version, with no window), is no hit for a reader of the shadow and
    counts once in that gap, as a read of it by key answers: neither head is live, or the
    namespace's alone is, so the read judges the namespace's head, which the head check
    answers for. The answer and the statements the request counts, with their parameters,
    are those of the namespace without a hidden version below both. Fails when the set
    ranks the key by a name whose head today the check serves though that name's version
    at the time asked is a delete: the key then leaves the set and counts in no gap."""
    deleted = replace(_MINE, at=_HALF_A_DAY_IN, deleted=True)
    if check == "expired":
        monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
        history = heads = (_MINE, deleted, _EXPIRED)
    else:
        history = (_MINE, deleted, _readable(at=_BETWEEN))
        heads = (deleted, _readable(at=_TODAY, text="harbor crane mike, today"))
    key = await _read_by_key(clickhouse, history, heads, READER, world_time=world_time)
    assert (key[0], key[2]) == (verdict, None)
    hidden = _hidden_in(way, at=_EARLIER, created=_EARLIER)
    answer, counted = await _search(
        clickhouse, (hidden, *history), world_time=world_time, reader=READER, heads=heads
    )
    answer_without, counted_without = await _search(
        clickhouse, history, world_time=world_time, reader=READER, heads=heads
    )
    assert _hits(answer_without) == _WITHOUT_M
    gap = "retention_window" if check == "expired" else "pending"
    assert _gap(answer_without, gap) == 1
    assert answer == answer_without
    assert counted == counted_without


# The reader's own versions of `m` in the shadow, of a life first written before the
# window: one an anonymizing expiry stamped, after the namespace's version, and the
# shadow's head today above it.
_ANONYMIZED = replace(_MINE, at=_HALF_A_DAY_IN, created=_LONG_AGO, redaction=ANONYMIZED_REASON)
_SHADOW_HEAD = replace(_MINE, at=_BETWEEN, created=_LONG_AGO)


@pytest.mark.parametrize("window", [True, False], ids=["window", "no-window"])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_the_other_names_anonymizing_expiry_passes_counts_as_a_read_by_key(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool, window: bool
) -> None:
    """A key whose namespace version is below an anonymizing expiry the shadow's life
    carries, and whose shadow head is above it, is judged by the shadow's head, the newer,
    as a read of it by key judges it: under a retention window that has passed the
    shadow's life the read answers `not_retained`, and the search serves no hit and
    counts the key once in `retention_window`; with no window both serve the shadow's
    head. The answer and the statements the request counts, with their parameters, are
    those of the namespace without a hidden version below both. Fails when the set tests
    the anonymizing expiry against the version the pick puts first, the namespace's
    under the window, whose name a read by key finds: the key then leaves the set and
    counts in no gap."""
    if window:
        monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
    namespace = _readable()
    history = (namespace, _ANONYMIZED, _SHADOW_HEAD)
    heads = (namespace, _SHADOW_HEAD)
    key = await _read_by_key(clickhouse, history, heads, READER, world_time=world_time)
    aged = ("not_retained", ["retention_window"], None)
    assert key == (aged if window else ("value", [], _SHADOW_HEAD.text))
    hidden = _hidden_in(way, at=_EARLIER, created=_EARLIER)
    answer, counted = await _search(
        clickhouse, (hidden, *history), world_time=world_time, reader=READER, heads=heads
    )
    answer_without, counted_without = await _search(
        clickhouse, history, world_time=world_time, reader=READER, heads=heads
    )
    if window:
        assert _hits(answer_without) == _WITHOUT_M
        assert _gap(answer_without, "retention_window") == 1
    else:
        served = ("m", f"{_SHADOW_HEAD.text} (#m)")
        assert _hits(answer_without) == [_SERVED[0], served, _SERVED[2]]
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("world_time", [False, True])
async def test_a_name_whose_head_today_another_person_keeps_is_judged_by_the_head_below_it(
    clickhouse: Any, world_time: bool
) -> None:
    """A key whose shadow head today is another person's kept version, above the
    reader's own version there, and whose namespace version at the time asked is older
    than the reader's own, is a hit for a reader of the shadow with the reader's own
    version, as a read of it by key serves it: on ClickHouse the read takes the shadow's
    head from its history below the kept version, and so does the set's check of the
    heads today, so the set ranks the reader's own version first. Fails when the set
    reads only the stored heads, which gives the shadow no head today: the pick then
    ranks the namespace's version, which the guards do not serve."""
    namespace = _readable()
    mine = replace(_MINE, at=_HALF_A_DAY_IN)
    theirs = _Version(SHADOW, "m", THEIRS, "harbor crane mike, theirs", 0.05, at=_BETWEEN)
    history, heads = (namespace, mine, theirs), (namespace, theirs)
    # The loader reads the other person's kept set, which the reader's statements leave out.
    reader = replace(READER, kept={SHADOW: frozenset({THEIRS[0]})})
    key = await _read_by_key(clickhouse, history, heads, reader, world_time=world_time)
    assert key == ("value", [], mine.text)
    answer, _ = await _search(
        clickhouse, history, world_time=world_time, reader=reader, heads=heads
    )
    # The stored vector is the stored head's, so the words leg alone ranks the reader's own
    # version, below the keys both legs rank.
    assert _hits(answer) == [_SERVED[0], _SERVED[2], ("m", f"{mine.text} (#m)")]


# The namespace's versions of `m`: one of a life first written before the window, at
# the time asked, ended by a delete after it, and the head today, of a later life.
_AGED = _readable(at=_BETWEEN, created=_LONG_AGO)
_AGED_END = replace(_AGED, at=_LATER, deleted=True)
_LATER_LIFE = _readable(at=_TODAY, created=_TODAY, text="harbor crane mike, today")


@pytest.mark.parametrize("window", [True, False], ids=["window", "no-window"])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_name_whose_life_at_the_time_asked_the_window_passed_leaves_the_key_to_the_other(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, world_time: bool, window: bool
) -> None:
    """A key whose namespace version at the time asked is of a life the retention window
    has passed, whose namespace head today is of a later life the head check serves, and
    whose shadow holds the reader's own older version, is a hit for a reader of the shadow
    with the version a read of it by key serves: under the window the read drops every
    version of the passed life, finds none of the namespace's and serves the reader's
    own; with no window it serves the namespace's, the newer. The answer and the
    statements the request counts, with their parameters, are those of the namespace
    without a hidden version below both. Fails when the set ranks the key by a name whose
    head at the time asked is of a life the window has passed: the legs then rank the
    namespace's text, which the guards do not serve, and the key is no hit."""
    if window:
        monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
    history, heads = (_MINE, _AGED, _AGED_END, _LATER_LIFE), (_MINE, _LATER_LIFE)
    served = _MINE if window else _AGED
    key = await _read_by_key(clickhouse, history, heads, READER, world_time=world_time)
    assert key == ("value", [], served.text)
    life = _LONG_AGO if way == "under-a-removal" else _EARLIER
    hidden = _hidden_in(way, at=_EARLIER, created=life)
    answer, counted = await _search(
        clickhouse, (hidden, *history), world_time=world_time, reader=READER, heads=heads
    )
    answer_without, counted_without = await _search(
        clickhouse, history, world_time=world_time, reader=READER, heads=heads
    )
    # The namespace's version at the time asked is no head today, so it has no stored
    # vector and the words leg alone ranks it, below the keys both legs rank.
    hit = ("m", f"{served.text} (#m)")
    expected = [_SERVED[0], hit, _SERVED[2]] if window else [_SERVED[0], _SERVED[2], hit]
    assert _hits(answer_without) == expected
    assert answer == answer_without
    assert counted == counted_without


# The reader's own version of `m` in the shadow with a stated start.
_STATED = replace(_MINE, valid_at=_WRITTEN)


@pytest.mark.parametrize("stated", [True, False], ids=["stated-dates-only", "any-dates"])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_name_whose_version_states_no_start_leaves_the_key_to_the_other_names_stated_one(
    clickhouse: Any, way: str, world_time: bool, stated: bool
) -> None:
    """A key whose namespace version at the time asked states no start, above the
    reader's own version in the shadow, which states one, is a hit for a reader of the
    shadow that asks for stated dates alone with the reader's own version, as a read of
    it by key serves it: the read withholds the namespace's version
    (`no_recorded_assertion`) and finds the shadow's. The other keys state no start and
    are withheld too. Without stated dates alone both serve the namespace's version, the
    newer. The answer and the statements the request counts, with their parameters, are
    those of the namespace without a hidden version below both. Fails when the set ranks
    the key by a name whose head at the time asked states no start: the legs then rank the
    namespace's text, which the guards do not serve, and the key is no hit."""
    namespace = _readable(at=_BETWEEN)
    history = (_STATED, namespace)
    served = _STATED if stated else namespace
    key = await _read_by_key(
        clickhouse, history, history, READER, world_time=world_time, stated_dates_only=stated
    )
    assert key == ("value", [], served.text)
    hidden = _hidden_in(way, at=_EARLIER, created=_EARLIER)
    answer, counted = await _search(
        clickhouse,
        (hidden, *history),
        world_time=world_time,
        reader=READER,
        heads=history,
        stated_dates_only=stated,
    )
    answer_without, counted_without = await _search(
        clickhouse,
        history,
        world_time=world_time,
        reader=READER,
        heads=history,
        stated_dates_only=stated,
    )
    hit = ("m", f"{served.text} (#m)")
    assert _hits(answer_without) == ([hit] if stated else [_SERVED[0], hit, _SERVED[2]])
    assert answer == answer_without
    assert counted == counted_without


# The namespace's head of `m` at the time asked, stated to hold from after the world time.
_STARTS_LATER = _readable(at=_BETWEEN, valid_at=_LATER, text="harbor crane mike, later")
# The reader's own version of `m` in the shadow, half a day in, with a stated start.
_STATED_HALF_A_DAY_IN = replace(_STATED, at=_HALF_A_DAY_IN)
# The shapes of a key whose namespace head at the time asked starts after the world time,
# so the namespace's version below it decides there, beside the reader's own version in
# the shadow that a read by key serves: the namespace's version that decides, with the
# reader's own, and what the search asks for beside its query. The namespace's version
# decides and is found, below the reader's own (`older`); it is newer than the reader's
# own and states no start, which stated dates alone withhold (`unstated`); it is newer and
# ended by the world time (`ended`); it is newer and found, of a status a read by key
# serves only after the served ones, which the search asks for (`duplicate`). In the
# shape `none` the namespace holds no version that starts by the world time.
_DECIDES_BELOW: dict[str, tuple[_Version | None, _Version, dict[str, Any]]] = {
    "older": (_readable(valid_at=_WRITTEN), _STATED_HALF_A_DAY_IN, {}),
    "unstated": (_readable(at=_HALF_A_DAY_IN), _STATED, {"stated_dates_only": True}),
    "ended": (_readable(at=_HALF_A_DAY_IN, valid_at=_WRITTEN, valid_to=_BETWEEN), _STATED, {}),
    "duplicate": (
        _readable(at=_HALF_A_DAY_IN, valid_at=_WRITTEN, status="duplicate"),
        _STATED,
        {"include_duplicates": True},
    ),
    "none": (None, _STATED, {}),
}


@pytest.mark.parametrize("shape", _DECIDES_BELOW)
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_name_whose_head_starts_after_the_world_time_is_picked_by_the_version_below(
    clickhouse: Any, way: str, shape: str
) -> None:
    """About a world time, a key whose namespace head at the time asked starts after that
    time, above a namespace version that decides then or none, beside the reader's own
    version in the shadow, is a hit for a reader of the shadow with the reader's own
    version, as a read of it by key serves it: the read judges the namespace by the
    version that decides, which is older than the reader's own, is withheld for its
    unstated start, ended by the world time or is of a status it serves after the reader's
    own, or finds no version of the namespace. The answer and the statements the request
    counts, with their parameters, are those of the namespace without a hidden version
    below both. Fails when the set's pick judges and orders each name by its newest
    version at the time asked, or orders the versions that decide by version alone: it
    then ranks the key by the namespace's head, whose text the guards do not serve, and
    the key is no hit."""
    below, mine, asked = _DECIDES_BELOW[shape]
    history = tuple(v for v in (below, mine, _STARTS_LATER) if v is not None)
    heads = (mine, _STARTS_LATER)
    stated = asked.get("stated_dates_only", False)
    key = await _read_by_key(
        clickhouse, history, heads, READER, world_time=True, stated_dates_only=stated
    )
    assert key == ("value", [], mine.text)
    hidden = _hidden_in(way, at=_EARLIER, created=_EARLIER)
    answer, counted = await _search(
        clickhouse, (hidden, *history), world_time=True, reader=READER, heads=heads, **asked
    )
    answer_without, counted_without = await _search(
        clickhouse, history, world_time=True, reader=READER, heads=heads, **asked
    )
    hit = ("m", f"{mine.text} (#m)")
    assert _hits(answer_without) == ([hit] if stated else [_SERVED[0], hit, _SERVED[2]])
    assert answer == answer_without
    assert counted == counted_without


async def test_a_name_whose_version_that_decides_is_hidden_leaves_the_key_to_the_other_name(
    clickhouse: Any,
) -> None:
    """About a world time, a key whose namespace head at the time asked starts after that
    time, above a hidden namespace version that decides then and a version the reader
    reads below that one, beside the reader's own version in the shadow, newer than the
    readable one and older than the hidden one, is a hit for a reader of the shadow with
    the reader's own version, as a read of it by key serves it: the read answers the
    namespace as a name that never existed, as its version that decides is hidden. The
    answer and the statements the request counts, with their parameters, are those of
    the namespace without the hidden version, where the reader's own version is the newer
    of the two that decide. Fails when the pick finds a name by a version the request may
    read below a hidden one that decides: it then places the namespace by the hidden
    version, above the reader's own, and ranks the key by the namespace's head, whose text
    the guards do not serve, and the key is no hit."""
    below = _readable(valid_at=_WRITTEN)
    hidden = _hidden(at=_HALF_A_DAY_IN + timedelta(hours=6), valid_at=_WRITTEN)
    mine = _STATED_HALF_A_DAY_IN
    history, heads = (below, mine, _STARTS_LATER), (mine, _STARTS_LATER)
    key = await _read_by_key(clickhouse, (hidden, *history), heads, READER, world_time=True)
    assert key == ("value", [], mine.text)
    answer, counted = await _search(
        clickhouse, (hidden, *history), world_time=True, reader=READER, heads=heads
    )
    answer_without, counted_without = await _search(
        clickhouse, history, world_time=True, reader=READER, heads=heads
    )
    assert _hits(answer_without) == [_SERVED[0], ("m", f"{mine.text} (#m)"), _SERVED[2]]
    assert answer == answer_without
    assert counted == counted_without


# A `high` namespace version of `m` hidden under the removal, half a day in, that holds at
# the world time; the reader's own version in the shadow, half a day after the namespace's
# head at the time asked, of a type a search for semantic memories leaves out; and the
# head today the reader's own later write left there, whose history row has not landed.
_HIGH_HALF_A_DAY_IN = _hidden(at=_HALF_A_DAY_IN, valid_at=_WRITTEN, sensitivity="high")
_MINE_OF_ANOTHER_TYPE = replace(_STATED, at=_BETWEEN + timedelta(hours=12), memory_type="episodic")
_MINE_LANDING = replace(_MINE_OF_ANOTHER_TYPE, at=_TODAY)


async def test_a_key_kept_for_a_gap_about_a_world_time_is_picked_as_without_a_hidden_version(
    clickhouse: Any,
) -> None:
    """About a world time, a search for semantic memories by a reader of the shadow over a
    key whose namespace head at the time asked starts after that time, above a version the
    reader reads that holds then and a hidden `high` one between the two that holds then
    too, beside the reader's own version in the shadow, of another type, under a head
    today whose history row has not landed, counts the key once as `pending` and answers
    as the namespace without the hidden version. The hidden version leaves the key out of
    the statement's first tests, and the key is kept for its shadow head today, judged by
    the versions the reader reads alone: the namespace is found there by the version the
    reader reads below its head. Fails when that second pick finds a name by the version
    that decides over every version, hidden ones too: the hidden one then makes the
    namespace not found, the pick takes the reader's own version, whose type fails the
    filter, and the key leaves the set uncounted."""
    below = _readable(valid_at=_WRITTEN)
    history, heads = (below, _STARTS_LATER, _MINE_OF_ANOTHER_TYPE), (_STARTS_LATER, _MINE_LANDING)
    asked: dict[str, Any] = {"reader": READER, "heads": heads, "memory_type": "semantic"}
    answer, counted = await _search(
        clickhouse, (_HIGH_HALF_A_DAY_IN, *history), world_time=True, **asked
    )
    answer_without, counted_without = await _search(clickhouse, history, world_time=True, **asked)
    assert _hits(answer_without) == _WITHOUT_M
    assert _gap(answer_without, "pending") == 1
    assert answer == answer_without
    assert counted == counted_without


@pytest.mark.parametrize("world_time", [False, True])
async def test_a_name_whose_version_that_decides_the_search_does_not_serve_leaves_the_key_to_the_other(
    clickhouse: Any, world_time: bool
) -> None:
    """A search that serves `duplicate` versions too, by a reader of the shadow, over a key
    whose namespace version at the time asked is a `duplicate` and whose reader's own
    version in the shadow above it is `superseded`, which the search does not serve, is a
    hit with the namespace's version, about the record alone and about a world time, as
    the guards answer the shadow `withdrawn` and serve the namespace's version; the answer
    is the namespace's without the shadow's version. Fails when the pick finds a name by a
    version that decides whatever its status: it then places the shadow above the
    namespace, as the newer of two versions of no default served status, and ranks the
    key by the shadow's head, whose text the guards do not serve, and the key is no
    hit."""
    duplicate = _readable(valid_at=_WRITTEN, status="duplicate")
    superseded = replace(_STATED_HALF_A_DAY_IN, status="superseded")
    asked: dict[str, Any] = {"reader": READER, "include_duplicates": True}
    answer, counted = await _search(
        clickhouse,
        (duplicate, superseded, _CURRENT),
        world_time=world_time,
        heads=(_CURRENT, superseded),
        **asked,
    )
    answer_without, counted_without = await _search(
        clickhouse, (duplicate, _CURRENT), world_time=world_time, heads=(_CURRENT,), **asked
    )
    assert _hits(answer_without) == _SERVED
    assert answer == answer_without
    assert counted == counted_without


# The readers of a key under one name: one with nothing to leave out, whose set tests no
# label, and those of `_LAYOUTS`.
_ONE_NAME_READERS = ("nothing-to-leave-out", *_LAYOUTS)


@pytest.mark.parametrize("window", [True, False], ids=["window", "no-window"])
@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("layout", _ONE_NAME_READERS)
async def test_a_key_deleted_since_whose_delete_the_window_removes_counts_as_a_read_by_key(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, layout: str, world_time: bool, window: bool
) -> None:
    """A key a delete ended after the time asked, whose delete is its head today and has
    passed its own expiry, is no hit and, under a retention window, counts once in
    `retention_window`, as a read of it by key answers `not_retained`: the head check
    answers for the key before the rule reads the delete. With no window it counts in no
    gap, as the read serves its version with `since: deleted`, which a search does not
    return. So for a reader with nothing to leave out, and for a reader who reads no
    shadow and one who reads it, beside a hidden version that decides the time asked or
    without it: the answer and the statements the request counts, with their parameters,
    are the same. Fails when the set leaves out every key a delete ended since, whatever
    the head check answers for its head today."""
    if window:
        monkeypatch.setattr(reads.settings, "retention_memory_days", _WINDOW_DAYS)
    plain = layout == "nothing-to-leave-out"
    readable = _readable() if plain else _readable_in(layout)
    delete = replace(readable, at=_LATER, deleted=True, expires_at=_LATER + timedelta(days=1))
    reader = LabelScope(targets=(NS,)) if plain else _reader(layout)
    history = (readable, delete)
    key = await _read_by_key(clickhouse, history, (delete,), reader, world_time=world_time)
    assert key[0] == ("not_retained" if window else "value")
    answer, counted = await _search(
        clickhouse, history, world_time=world_time, reader=reader, heads=(delete,)
    )
    assert _hits(answer) == _WITHOUT_M
    assert _gap(answer, "retention_window") == (1 if window else None)
    if plain:
        return
    hidden = _hidden_as(layout, at=_BETWEEN)
    answer_with, counted_with = await _search(
        clickhouse, (*history, hidden), world_time=world_time, reader=reader, heads=(delete,)
    )
    assert answer_with == answer
    assert counted_with == counted


async def test_a_search_with_nothing_to_leave_out_misses_a_delete_due_past_its_horizon(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For a reader with nothing to leave out, under a retention window, a key a delete
    ended after the time asked, whose delete is its head today and passes its own expiry
    after the set's horizon and by the second the guards read, is no hit and counts in no
    gap, though a read of it by key at that second answers `not_retained`: the set tests
    its deletes at the horizon, where the delete still ends the key, and nothing refuses
    the search past it. The miss depends on the time alone, as the set of such a reader
    reads no version it may not read. Fails when the search is refused past its horizon
    or counts the key."""
    _guards_read_at(monkeypatch, _PAST_HORIZON)
    readable = _readable()
    delete = replace(readable, at=_LATER, deleted=True, expires_at=_PAST_HORIZON)
    reader, history = LabelScope(targets=(NS,)), (readable, delete)
    key = await _read_by_key(clickhouse, history, (delete,), reader, world_time=False)
    assert key == ("not_retained", ["retention_window"], None)
    answer, _ = await _search(clickhouse, history, world_time=False, reader=reader, heads=(delete,))
    assert _hits(answer) == _WITHOUT_M
    assert _gap(answer, "retention_window") is None


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("layout", _LAYOUTS)
async def test_a_key_deleted_since_whose_later_head_the_history_lacks_counts_as_a_read_by_key(
    clickhouse: Any, layout: str, world_time: bool
) -> None:
    """A key a delete ended after the time asked, whose head today is a version of a
    later life that the history lacks, is no hit for a reader whose labels can leave a
    version out and counts once in `pending`, as a read of it by key answers: the head
    check answers for the key before the rule reads the delete. So for a reader who reads
    no shadow and one who reads it, beside a hidden version that decides the time asked
    or without it: the answer and the statements the request counts, with their
    parameters, are the same. Fails when the set of such a reader leaves out every key a
    delete ended since, whatever the head check answers for its head today."""
    readable = _readable_in(layout)
    delete = replace(readable, at=_LATER, deleted=True)
    text = "harbor crane mike, today"
    today = _readable_in(layout, at=_TODAY, text=text, created=_TODAY)
    reader, history = _reader(layout), (readable, delete)
    key = await _read_by_key(clickhouse, history, (today,), reader, world_time=world_time)
    assert (key[0], key[2]) == ("pending", None)
    answer, counted = await _search(
        clickhouse, history, world_time=world_time, reader=reader, heads=(today,)
    )
    assert _hits(answer) == _WITHOUT_M
    assert _gap(answer, "pending") == 1
    hidden = _hidden_as(layout, at=_BETWEEN)
    answer_with, counted_with = await _search(
        clickhouse, (*history, hidden), world_time=world_time, reader=reader, heads=(today,)
    )
    assert answer_with == answer
    assert counted_with == counted


async def _listed(
    clickhouse: Any,
    history: tuple[_Version, ...],
    heads: tuple[_Version, ...],
    *,
    world_time: bool,
    reader: LabelScope = READER,
    world: datetime = _ASKED,
    stated_dates_only: bool = False,
    include_superseded: bool = False,
    tags: tuple[str, ...] = (),
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """The one page of `memory.list` under `reader`'s scope at the time asked, about the
    record alone or about `world` as a world time too, with `stated_dates_only`,
    `include_superseded` and the tag filter `tags`, over a namespace whose history holds
    `history` and whose heads today are `heads`, and the statements the request
    counted."""
    ch = clickhouse(_setup(history, heads), reader)
    times = {"known_as_of": _ASKED} | ({"as_of": world} if world_time else {})
    input = MemoryListInput(
        org=ORG,
        namespace=NS,
        agent="a",
        limit=10,
        stated_dates_only=stated_dates_only,
        include_superseded=include_superseded,
        tags=list(tags),
        **times,
    )
    asked = past_time_list.asked(input)
    assert asked is not None
    with request_work.http_owner({}):
        out = await past_time_list.list_at(input, *asked)
    assert out.next_cursor is None
    return out.model_dump(), ch.counted()


async def _list(clickhouse: Any, *args: Any, **asked: Any) -> Any:
    """The page of `_listed`."""
    page, _ = await _listed(clickhouse, *args, **asked)
    return page


async def _read_key(
    clickhouse: Any,
    history: tuple[_Version, ...],
    heads: tuple[_Version, ...],
    *,
    world_time: bool,
    reader: LabelScope = READER,
    world: datetime = _ASKED,
    stated_dates_only: bool = False,
) -> Any:
    """What a read of the key `m` under `reader`'s scope at the time asked, about the
    record alone or about `world` as a world time too, with `stated_dates_only`, answers
    with its coverage, over a namespace whose history holds `history` and whose heads
    today are `heads`."""
    clickhouse(_setup(history, heads), reader)
    instants = resolve_instants(known_as_of=_ASKED, as_of=world if world_time else None, now=_NOW)
    assert instants is not None
    with request_work.http_owner({}):
        read = await reads.read_keys(
            ORG, NS, ("a", "-", "-"), ["m"], instants, stated_dates_only=stated_dates_only
        )
    answer = read.answers["m"]
    return answer.verdict, sorted(answer.gaps), read.coverage.model_dump()


def _gap_count(coverage: Any, reason: str) -> int | None:
    """How many answers the coverage counts in its gap `reason`: removed by the retention
    window (`retention_window`), or behind the history (`pending`)."""
    gaps = [gap for gap in coverage["gaps"] if gap["reason"] == reason]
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
                (
                    await _search(
                        clickhouse,
                        versions[:-1],
                        world_time=world_time,
                        reader=READER,
                        current=versions[-1],
                    )
                )[0],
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
    both = (readable, _hidden_in(way, at=_BETWEEN), delete)
    runs = await _three_reads(clickhouse, both, held, world_time=world_time)
    (key, answer, page), (key_without, answer_without, page_without) = runs
    assert key_without[:2] == ("not_retained", ["retention_window"])
    assert key == key_without
    assert _hits(answer_without) == _WITHOUT_M
    assert answer == answer_without
    assert [e["memory_key"] for e in page_without["entries"]] == ["a", "z"]
    assert _gap_count(page_without["coverage"], "retention_window") == 1
    assert _gap_count(page["coverage"], "retention_window") == 1
    assert page == page_without


async def _key_and_listed(
    clickhouse: Any,
    versions: tuple[_Version, ...],
    *,
    world_time: bool,
    include_superseded: bool = False,
    tags: tuple[str, ...] = (),
    **asked: Any,
) -> tuple[Any, Any, list[tuple[str, dict[str, Any]]]]:
    """A read of the key `m` and the list over a namespace whose history holds `versions`,
    with their heads today (`_heads`), each under what `asked` names of `_listed`'s
    reader, world time and `stated_dates_only`, the list with `include_superseded` and
    the tag filter `tags` too, and the statements the list counted."""
    heads = _heads(versions)
    key = await _read_key(clickhouse, versions, heads, world_time=world_time, **asked)
    page, counted = await _listed(
        clickhouse,
        versions,
        heads,
        world_time=world_time,
        include_superseded=include_superseded,
        tags=tags,
        **asked,
    )
    return key, page, counted


async def _key_and_list(clickhouse: Any, *args: Any, **asked: Any) -> tuple[Any, Any]:
    """The read of the key and the page of `_key_and_listed`."""
    key, page, _ = await _key_and_listed(clickhouse, *args, **asked)
    return key, page


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("shape", ["deleted", "live"])
@pytest.mark.parametrize("way", HIDDEN)
async def test_a_key_hidden_at_the_time_asked_beside_a_live_head_counts_as_a_read_by_key_answers(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, way: str, shape: str, world_time: bool
) -> None:
    """A key whose version at the time asked is hidden, above one the reader reads, with
    two heads today the reader reads: a live one in the shadow that the reader's own
    later write left, and one in the namespace that the retention window removes, the
    delete that write's supersession left there (`deleted`) or a live version past its
    own expiry (`live`). A read by key serves the shadow's head today, which the window
    keeps, and answers the namespace's `not_retained`: of the two names it picks the one
    that holds a version the reader reads at the time asked. The list counts the key
    once as `retention_window`, as in the namespace without the hidden version. Fails
    when the list judges such a key by the head served today alone: the list counts no
    gap where a read of the key answers `not_retained`."""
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
    both = (readable, _hidden_in(way, at=_BETWEEN), *later)
    key, page = await _key_and_list(clickhouse, both, world_time=world_time)
    key_without, page_without = await _key_and_list(
        clickhouse, (readable, *later), world_time=world_time
    )
    assert key[:2] == ("not_retained", ["retention_window"])
    assert key == key_without
    assert [e["memory_key"] for e in page["entries"]] == ["a", "z"]
    assert _gap_count(page["coverage"], "retention_window") == 1
    assert page == page_without


@pytest.mark.parametrize("world_time", [False, True])
async def test_a_key_hidden_under_the_name_a_read_by_key_serves_counts_the_other_names_answer(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, world_time: bool
) -> None:
    """A key whose version at the time asked is hidden under a removal in the namespace,
    above one the reader reads there, whose head there today is a live version the reader
    reads, beside a version in the shadow that the reader's own write left after that
    time, past its own expiry. A read by key serves the namespace's head today, drops that
    name for its hidden deciding version, and answers the shadow's `not_retained`; the
    list counts the key once as `retention_window`, as that read answers. Fails when the
    list judges such a key by the head served today alone: the head check serves it, and
    the list counts no gap."""
    monkeypatch.setattr(settings, "retention_memory_days", 3650)
    mine = _Version(
        SHADOW,
        "m",
        MINE,
        "harbor crane mike, mine",
        0.2,
        at=_LATER,
        expires_at=_LATER + timedelta(days=1),
    )
    versions = (_readable(), _hidden(at=_BETWEEN), mine, _CURRENT)
    key, page = await _key_and_list(clickhouse, versions, world_time=world_time)
    assert key[:2] == ("not_retained", ["retention_window"])
    assert [e["memory_key"] for e in page["entries"]] == ["a", "z"]
    assert _gap_count(page["coverage"], "retention_window") == 1


# A reader who reads the shadow's label set 1 and knows sets 1 and 2 for kept sets, so a
# read at a past time leaves out another person's kept version (`label_scope.unkept_and`).
_KEEPER = replace(READER, kept={SHADOW: frozenset({MINE[0], THEIRS[0]})})

# A label set of the shadow the reader neither reads nor keeps: a version in it stays
# among the versions a read at a past time reads, and hides the key where it decides.
_UNREAD = (3, ("group:harbor",))
# The first write a restore of an older snapshot can give a version, which the 3650-day
# window the both-names tests set has passed: a read by key and the list's rule drop
# such a version before they decide, where the statement that names the keys still
# reads it.
_RESTORED = datetime(2010, 1, 1, tzinfo=UTC)


def _under_both_names(
    shape: str, newer: str, *, deletes: bool = False
) -> tuple[tuple[_Version, ...], tuple[_Version, ...]]:
    """The history of the key `m` under both names, and that history less its hidden
    versions: in the namespace a version the reader reads below one hidden under a
    removal, and a head today past its own expiry, which the window removes; in the
    shadow the reader's own version of `shape`, below one in a label set the reader
    neither reads nor keeps (`_UNREAD`) whose first write the window has passed
    (`_RESTORED`), below another person's kept version that starts after the time asked,
    and a live head today. `newer` names the name whose version the reader reads is the
    newer one; with `deletes` the hidden versions are deletes."""
    shadow_at, namespace_at = _WRITTEN, _WRITTEN + timedelta(hours=1)
    if newer == "shadow":
        shadow_at, namespace_at = namespace_at, shadow_at
    own: dict[str, Any] = {
        "live": {},
        "expired": {"expires_at": _BETWEEN},
        "withdrawn": {"status": "superseded"},
        "listed": {"status": "superseded"},
        "aged": {"created": datetime(2010, 1, 1, tzinfo=UTC)},
        "unstated": {},
        "redacted": {"redaction": "owner request"},
        "ended": {"valid_to": _BETWEEN},
        # Ended before its first write, with no stated start: it has no start.
        "unstarted": {"valid_to": _WRITTEN - timedelta(days=1)},
    }[shape]
    mine = _Version(SHADOW, "m", MINE, "harbor crane mike, mine", 0.2, at=shadow_at, **own)
    readable = _readable(at=namespace_at)
    hidden = (
        _hidden(at=_BETWEEN, deleted=deletes),
        _Version(
            SHADOW,
            "m",
            _UNREAD,
            _HIDDEN_TEXT,
            0.05,
            at=_BETWEEN + timedelta(hours=1),
            deleted=deletes,
            created=_RESTORED,
        ),
        _Version(
            SHADOW,
            "m",
            THEIRS,
            _HIDDEN_TEXT,
            0.05,
            at=_BETWEEN + timedelta(hours=2),
            valid_at=_LATER,
            deleted=deletes,
        ),
    )
    # The namespace's head today, past its own expiry, and the shadow's, live.
    today = (
        replace(readable, at=_LATER, expires_at=_LATER + timedelta(days=1)),
        replace(
            mine,
            at=_LATER + timedelta(hours=1),
            created=_LATER,
            expires_at=None,
            status="active",
            redaction="",
            valid_to=None,
        ),
    )
    return (mine, readable, *hidden, *today), (mine, readable, *today)


# What the list asks beside the time for a shape of `_under_both_names`, and the shapes
# whose version under the shadow the list serves.
_ASKS: dict[str, dict[str, bool]] = {
    "unstated": {"stated_dates_only": True},
    "redacted": {"stated_dates_only": True},
    "listed": {"include_superseded": True},
}
_SERVED_UNDER_THE_SHADOW = ("expired", "redacted", "listed", "unstarted")


@pytest.mark.parametrize(
    ("shape", "newer", "world_time", "answered", "counted"),
    [
        ("expired", "namespace", False, "not_retained", None),
        ("expired", "namespace", True, "not_retained", None),
        ("expired", "shadow", False, "ended", None),
        ("expired", "shadow", True, "ended", None),
        ("withdrawn", "namespace", False, "value", 1),
        ("withdrawn", "namespace", True, "not_retained", 1),
        ("listed", "namespace", False, "value", None),
        ("listed", "namespace", True, "not_retained", None),
        ("aged", "namespace", False, "not_retained", 1),
        ("aged", "namespace", True, "not_retained", 1),
        ("unstated", "namespace", False, "not_retained", 1),
        ("unstated", "namespace", True, "not_retained", 1),
        ("redacted", "namespace", False, "redacted", None),
        ("redacted", "namespace", True, "redacted", None),
        ("ended", "namespace", True, "not_retained", 1),
    ],
)
async def test_a_key_hidden_under_both_names_counts_as_the_namespace_without_them(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    newer: str,
    world_time: bool,
    answered: str,
    counted: int | None,
) -> None:
    """A key whose version at the time asked is hidden under a removal in the namespace,
    above one the reader reads there, and in the shadow is one in a label set the reader
    neither reads nor keeps whose first write the retention window has passed, above the
    reader's own version there and below another person's kept version, with a head
    today in the namespace that the window removes and a live one in the shadow
    (`_under_both_names`). The list ranks the names as it judges a key it names, by its
    own rule, which drops the version the window passed and judges the reader's, so it
    counts the key as the namespace without the hidden versions does. It serves the
    reader's version past its expiry (`expired`), a `superseded` one with
    `include_superseded` (`listed`) and, with `stated_dates_only`, a redacted one with
    no stated start (`redacted`), and counts no gap. It serves no `superseded` version
    otherwise (`withdrawn`), none whose life the window removed (`aged`), with
    `stated_dates_only` none with no stated start (`unstated`), and about the world time
    none that ended by then (`ended`), and then picks the name whose version the reader
    reads is newer and counts the namespace's head once as `retention_window`. A read by
    key, which serves any status about the record alone, the live ones about a world
    time and no version past its expiry, answers `value` and `ended` or `not_retained`
    there. The list and a read by key leave the other person's kept version out, so each
    answers as in the namespace without that version alone, the list with the same
    statements. The statement that names the keys reads the version the window passed,
    so where the namespace without the hidden versions lists the key with the reader's
    version this one leaves it out: the whole pages, with the entries and what the
    coverage counts of them, are compared where neither lists it. Fails when the list
    ranks the names by the rule of a read by key, which counts `retention_window` for an
    expired version and none for a `superseded` one about the record alone, or pins the
    statuses to the live ones, which counts `retention_window` for a `superseded`
    version the list serves."""
    monkeypatch.setattr(settings, "retention_memory_days", 3650)
    versions, without = _under_both_names(shape, newer)
    unkept = tuple(v for v in versions if v.label != THEIRS)
    asked = {"reader": _KEEPER} | _ASKS.get(shape, {})
    key, page, sent = await _key_and_listed(clickhouse, versions, world_time=world_time, **asked)
    key_unkept, page_unkept, sent_unkept = await _key_and_listed(
        clickhouse, unkept, world_time=world_time, **asked
    )
    _, page_without = await _key_and_list(clickhouse, without, world_time=world_time, **asked)
    assert key[0] == answered
    assert key == key_unkept
    # With `stated_dates_only` the list withholds `a` and `z`, which state no start.
    listed = ["m"] if shape in _SERVED_UNDER_THE_SHADOW else []
    if not _ASKS.get(shape, {}).get("stated_dates_only"):
        listed = sorted(["a", "z", *listed])
    assert [e["memory_key"] for e in page_without["entries"]] == listed
    assert _gap_count(page["coverage"], "retention_window") == counted
    assert _gap_count(page_without["coverage"], "retention_window") == counted
    assert page == page_unkept
    assert sent == sent_unkept
    if shape not in _SERVED_UNDER_THE_SHADOW:
        assert page == page_without


@pytest.mark.parametrize(
    ("shape", "world", "deletes", "answered", "counted"),
    [
        # No stored start is at or before a world time before 1970.
        ("live", datetime(1960, 1, 1, tzinfo=UTC), True, "not_retained", 1),
        # Every version of the key, but the shadow's restored one, is first written later.
        ("live", datetime(2025, 12, 1, tzinfo=UTC), True, "not_retained", 1),
        # The reader's version has no start, so it holds then.
        ("unstarted", datetime(2025, 12, 1, tzinfo=UTC), True, "value", None),
        # Every stored start is at or before one past the end of a DateTime column.
        ("withdrawn", datetime(2200, 1, 1, tzinfo=UTC), False, "not_retained", 1),
    ],
)
async def test_a_key_hidden_under_both_names_about_a_world_time_before_or_after_its_versions_counts_as_without_them(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
    world: datetime,
    deletes: bool,
    answered: str,
    counted: int | None,
) -> None:
    """The key of `_under_both_names` about a world time before 1970 and one before the
    first write of every version but the restored one, with its hidden versions deletes,
    which the naming statement then leaves the key out for, and one past 2106: the list
    ranks the names as the namespace without the hidden versions judges them, where no
    version holds by the first two and the shadow's `superseded` version is not served by
    the last, and counts the namespace's head once as `retention_window`, as that
    namespace and a read by key do. About the second time, a version of the reader's that
    ended before it was first written has no start, so it holds then (`unstarted`): the
    list serves it, as a read by key does, and counts no gap; the naming statement leaves
    the key out there, where that namespace lists it, so only the gap counts are compared
    with that namespace. In each case the list and a read by key answer as in the
    namespace without the other person's kept version alone, the list with the same
    statements. Fails when the list takes the reader's live version as the one that
    decides where it holds only after the world time, which picks the shadow and counts
    no gap, or takes a version with no start as one that holds at no time, which picks
    the namespace and counts `retention_window`."""
    monkeypatch.setattr(settings, "retention_memory_days", 3650)
    versions, without = _under_both_names(shape, "namespace", deletes=deletes)
    unkept = tuple(v for v in versions if v.label != THEIRS)
    asked = {"reader": _KEEPER, "world": world}
    key, page, sent = await _key_and_listed(clickhouse, versions, world_time=True, **asked)
    key_unkept, page_unkept, sent_unkept = await _key_and_listed(
        clickhouse, unkept, world_time=True, **asked
    )
    _, page_without = await _key_and_list(clickhouse, without, world_time=True, **asked)
    assert key[0] == answered
    assert key == key_unkept
    assert _gap_count(page["coverage"], "retention_window") == counted
    assert _gap_count(page_without["coverage"], "retention_window") == counted
    assert page == page_unkept
    assert sent == sent_unkept
    if shape not in _SERVED_UNDER_THE_SHADOW:
        assert page == page_without


async def test_a_key_whose_hidden_versions_hold_after_the_world_time_counts_as_without_them(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """About a world time, a key whose only version above the namespace's last delete is
    one hidden under a removal that holds only after that time, with a live head there
    today the reader reads, beside the reader's own version in the shadow below that
    delete and another person's version above it, hidden too, with a head there today
    that the retention window removes. The naming statement leaves the key out for the
    hidden version under each name. The list's rule decides nothing in the namespace,
    where no version above the delete holds then, and ranks it by that delete, newer
    than the reader's version in the shadow: it picks the namespace, whose head the check
    serves, and counts no gap, as the namespace without the hidden versions does, and a
    read by key answers `no_recorded_assertion`. Fails when the list takes the hidden
    version above the delete as the one that decides: it drops the namespace, picks the
    shadow and counts `retention_window`."""
    monkeypatch.setattr(settings, "retention_memory_days", 3650)
    mine = _Version(
        SHADOW, "m", MINE, "harbor crane mike, mine", 0.2, at=_WRITTEN + timedelta(hours=3)
    )
    readable = (_readable(), _readable(at=_WRITTEN + timedelta(hours=6), deleted=True))
    hidden = (
        _hidden(at=_BETWEEN, valid_at=_LATER),
        _Version(SHADOW, "m", THEIRS, _HIDDEN_TEXT, 0.05, at=_BETWEEN + timedelta(hours=1)),
    )
    # The namespace's head today, live, and the shadow's, past its own expiry.
    today = (_CURRENT, replace(mine, at=_LATER, expires_at=_LATER + timedelta(days=1)))
    versions = (mine, *readable, *hidden, *today)
    key, page = await _key_and_list(clickhouse, versions, world_time=True)
    _, page_without = await _key_and_list(clickhouse, (mine, *readable, *today), world_time=True)
    assert key[0] == "no_recorded_assertion"
    assert _gap_count(page["coverage"], "retention_window") is None
    assert page == page_without


@pytest.mark.parametrize("world_time", [False, True])
async def test_a_key_hidden_under_the_name_a_read_by_key_serves_counts_a_later_head_the_history_lacks(
    clickhouse: Any, world_time: bool
) -> None:
    """A key whose version at the time asked is hidden under a removal in the namespace,
    above one the reader reads there, whose head there today is a live version the reader
    reads, beside a head in the shadow that the reader's own write left after that time,
    past its own expiry, whose history row has not landed. A read by key serves the
    namespace's head today, drops that name for its hidden deciding version, and answers
    the shadow's `pending`; the list counts the key once as `pending`, as that read
    answers, though the shadow's life began after the time asked. Fails when the list
    counts such a key only for a head whose life began by the time asked: it counts no
    gap."""
    later = _Version(
        SHADOW,
        "m",
        MINE,
        "harbor crane mike, mine",
        0.2,
        at=_LATER,
        expires_at=_LATER + timedelta(days=1),
        created=_LATER,
    )
    history = (_readable(), _hidden(at=_BETWEEN), _CURRENT)
    heads = (_CURRENT, later)
    key = await _read_key(clickhouse, history, heads, world_time=world_time)
    page = await _list(clickhouse, history, heads, world_time=world_time)
    assert key[:2] == ("pending", ["pending"])
    assert [e["memory_key"] for e in page["entries"]] == ["a", "z"]
    assert _gap_count(page["coverage"], "pending") == 1


# The reader's later write of its own kept version of `m` in the shadow (`_MINE`, written
# before the time asked), the head today.
_MINE_TODAY = replace(_MINE, at=_TODAY)


@pytest.mark.parametrize(
    ("theirs", "world_time"),
    [
        pytest.param({}, False, id="version"),
        pytest.param({}, True, id="version-about-a-world-time"),
        pytest.param({"deleted": True}, False, id="delete"),
        pytest.param({"deleted": True}, True, id="delete-about-a-world-time"),
        pytest.param(
            {"deleted": True, "valid_at": _LATER}, True, id="delete-starting-after-the-world-time"
        ),
    ],
)
async def test_a_key_whose_version_at_the_time_asked_is_another_persons_kept_one_is_listed(
    clickhouse: Any, theirs: dict[str, Any], world_time: bool
) -> None:
    """A key held in the shadow alone, whose version at the time asked is another
    person's kept version, a delete or not, above the reader's own kept version, below
    the reader's own head today. A read by key leaves the other person's kept version
    out, so the reader's version decides and is served; the list names the key and lists
    it as in the namespace without that version, with the same statements, about the
    record alone and about a world time, where that version starts after the world time
    too. Fails when the statement that names the keys judges whether the version that
    decides is one the reader may read over every version under the name, the other
    person's kept version too: it names no key, and the page leaves the key out and
    counts no gap."""
    versions = (_MINE, _Version(SHADOW, "m", THEIRS, _HIDDEN_TEXT, 0.05, at=_BETWEEN, **theirs))
    key, page, sent = await _key_and_listed(
        clickhouse, (*versions, _MINE_TODAY), world_time=world_time, reader=_KEEPER
    )
    key_without, page_without, sent_without = await _key_and_listed(
        clickhouse, (_MINE, _MINE_TODAY), world_time=world_time, reader=_KEEPER
    )
    assert key[0] == "value"
    assert key == key_without
    assert [e["memory_key"] for e in page_without["entries"]] == ["a", "m", "z"]
    assert [e["memory_key"] for e in page["entries"]] == ["a", "m", "z"]
    assert page == page_without
    assert sent == sent_without


@pytest.mark.parametrize("head", ["own", "kept"])
@pytest.mark.parametrize(
    ("theirs", "world_time"),
    [
        pytest.param({}, False, id="version"),
        pytest.param({}, True, id="version-about-a-world-time"),
        pytest.param({"deleted": True}, False, id="delete"),
        pytest.param({"deleted": True}, True, id="delete-about-a-world-time"),
        pytest.param(
            {"deleted": True, "valid_at": _LATER}, True, id="delete-starting-after-the-world-time"
        ),
    ],
)
async def test_under_postgres_a_key_whose_version_at_the_time_asked_is_another_persons_kept_one_is_listed(
    clickhouse: Any,
    monkeypatch: pytest.MonkeyPatch,
    theirs: dict[str, Any],
    world_time: bool,
    head: str,
) -> None:
    """Under the Postgres authority, a key held in the shadow alone whose version at the
    time asked is another person's kept version, a delete or not, above the reader's own
    kept version, with the shadow row key's authority head the reader's own head today or
    that kept version itself. A read by key takes a kept head's place from the history and
    leaves the kept version out, so the reader's version decides and is served; the list
    names the key and lists it as in the namespace without that version, with the same
    statements and the same authority reads. Fails when the statement that names the keys
    judges the version that decides over every version under the name, the other person's
    kept version too: it names no key. Where that version is the authority's head, fails
    too when the authority's heads are read under the whole label condition alone: its row
    key has no head, so the key answers as missing and the page leaves it out."""
    calls: list[list[str]] = []

    def authority(setup: list[str], reader: LabelScope) -> Any:
        ch = clickhouse(setup, reader)
        calls.append(_authority(ch, monkeypatch))
        return ch

    today = (_MINE_TODAY,) if head == "own" else ()
    versions = (_MINE, _Version(SHADOW, "m", THEIRS, _HIDDEN_TEXT, 0.05, at=_BETWEEN, **theirs))
    key, page, sent = await _key_and_listed(
        authority, (*versions, *today), world_time=world_time, reader=_KEEPER
    )
    key_without, page_without, sent_without = await _key_and_listed(
        authority, (_MINE, *today), world_time=world_time, reader=_KEEPER
    )
    assert key[0] == "value"
    assert key == key_without
    assert [e["memory_key"] for e in page["entries"]] == ["a", "m", "z"]
    assert page == page_without
    assert [sql for sql, _ in sent] == [sql for sql, _ in sent_without]
    assert calls[:2] == calls[2:] and "heads_with_undelivered" in calls[0]


# Another person's kept version of `m` in the shadow, its row key's head today, above the
# reader's own version there half a day in; and a namespace version between the two.
_KEPT_ABOVE_MINE = _Version(SHADOW, "m", THEIRS, _HIDDEN_TEXT, 0.05, at=_BETWEEN)
_MINE_HALF_A_DAY_IN = replace(_MINE, at=_HALF_A_DAY_IN)
_NAMESPACE_LATER = _readable(at=_HALF_A_DAY_IN + timedelta(hours=6))
# The versions the reader reads below the kept head, with the one a read by key serves: a
# namespace version below the reader's own (`shadow-newer`), none (`shadow-alone`), or a
# namespace version above the reader's own (`namespace-newer`).
_BELOW_A_KEPT_HEAD: dict[str, tuple[tuple[_Version, ...], _Version]] = {
    "shadow-newer": ((_readable(), _MINE_HALF_A_DAY_IN), _MINE_HALF_A_DAY_IN),
    "shadow-alone": ((_MINE_HALF_A_DAY_IN,), _MINE_HALF_A_DAY_IN),
    "namespace-newer": ((_MINE_HALF_A_DAY_IN, _NAMESPACE_LATER), _NAMESPACE_LATER),
}


@pytest.mark.parametrize("world_time", [False, True])
@pytest.mark.parametrize("shape", _BELOW_A_KEPT_HEAD)
async def test_under_postgres_a_search_picks_the_version_a_read_by_key_serves_below_a_kept_head(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, shape: str, world_time: bool
) -> None:
    """Under the Postgres authority, a key whose shadow row key's head today is another
    person's kept version, above the reader's own version there, beside a namespace
    version below or above the reader's own or alone, is a hit for a reader of the shadow
    with the version a read of it by key serves, about the record alone and about a world
    time: the read takes the shadow's head from the history below the kept version, and
    so does the search's set, as on ClickHouse. The answer is the one on ClickHouse, with
    the delivery wait and the refusal probe played as finding nothing owed or refused.
    Fails when the set gives such a row key no head today under the Postgres authority: the
    pick then finds no version of the shadow and ranks the key by the namespace's text,
    which the guards do not serve where the reader's own version is the newer, and the
    key is no hit."""
    held, served = _BELOW_A_KEPT_HEAD[shape]
    history = (*held, _KEPT_ABOVE_MINE)
    heads = (*(v for v in held if v.namespace == NS), _KEPT_ABOVE_MINE)
    on_clickhouse, _ = await _search(
        clickhouse, history, world_time=world_time, reader=_KEEPER, heads=heads
    )
    authority, calls = _under_the_authority(clickhouse, monkeypatch)
    key = await _read_by_key(authority, history, heads, _KEEPER, world_time=world_time)
    assert key == ("value", [], served.text)
    answer, _ = await _search(
        authority, history, world_time=world_time, reader=_KEEPER, heads=heads
    )
    assert ("m", f"{served.text} (#m)") in _hits(answer)
    assert answer == on_clickhouse
    assert "heads_with_undelivered" in calls[1]


# The version of another person's kept version of `m` over the reader's own, and its
# revision as the journal holds it while its delivery to ClickHouse is owed.
_KEPT_VERSION = record_bound_ns(_KEPT_ABOVE_MINE.at)
_OWED_KEPT = _revision(_KEPT_VERSION, THEIRS[0])


@pytest.mark.parametrize("world_time", [False, True])
async def test_under_postgres_a_kept_head_whose_delivery_is_owed_answers_as_never_written(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, world_time: bool
) -> None:
    """Under the Postgres authority, a key whose shadow row key's authority head is another
    person's kept version whose delivery to ClickHouse is owed, above the reader's own
    version there and beside a namespace version below it, is a hit for a reader of the
    shadow with the reader's own version, as a read of it by key serves it, about the
    record alone and about a world time, and the answer is the one on ClickHouse of the
    namespace that never held the kept version: ClickHouse's head of the row key is still
    the reader's own version, the set ranks it, and the guards take the shadow's head from
    the history whatever its version, as every revision the history lacks is then listed.
    Fails when the guards drop the key because the history lacks the kept head, or judge
    the shadow by the authority's kept head."""
    held = (_readable(), _MINE_HALF_A_DAY_IN)
    never, _ = await _search(clickhouse, held, world_time=world_time, reader=_KEEPER, heads=held)
    authority, calls = _under_the_authority(clickhouse, monkeypatch, owed=True)
    key = await _read_by_key(authority, held, held, _KEEPER, world_time=world_time)
    assert key == ("value", [], _MINE_HALF_A_DAY_IN.text)
    answer, _ = await _search(authority, held, world_time=world_time, reader=_KEEPER, heads=held)
    assert ("m", f"{_MINE_HALF_A_DAY_IN.text} (#m)") in _hits(answer)
    assert answer == never
    assert "heads_with_undelivered" in calls[1]


def _under_the_authority(
    clickhouse: Any, monkeypatch: pytest.MonkeyPatch, *, owed: bool = False
) -> tuple[Any, list[list[str]]]:
    """A `clickhouse` that plays the Postgres authority's head reads by the rows of each
    database it makes (`_authority`), and the calls of those reads for each database. With
    `owed`, the authority's head of the shadow's row key of `m` is the kept version
    `_KEPT_VERSION`, which ClickHouse lacks, its delivery owed (`_OWED_KEPT`): no head under
    the reader's label, the kept head read with its revisions, and the shadow's head
    version. The whole request runs under the authority, its delivery wait and refusal
    probe played as finding nothing owed and nothing refused."""
    calls: list[list[str]] = []

    def authority(setup: list[str], reader: LabelScope) -> Any:
        ch = clickhouse(setup, reader)
        calls.append(_authority(ch, monkeypatch))
        if owed:
            _owe_the_kept_head(ch, monkeypatch, calls[-1])
        return ch

    async def delivered(*_a: Any, **_k: Any) -> bool:
        return False

    async def refused(probes: list[Any]) -> list[bool]:
        return [False] * len(probes)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(search.pg_validation, "admit", delivered)
    monkeypatch.setattr(reads.refusal_store, "refused_values_many", refused)
    return authority, calls


def _owe_the_kept_head(ch: Any, monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    """Plays the authority's head of the shadow's row key of `m` as `_KEPT_VERSION` over
    `_authority`'s reads of `ch`, where ClickHouse's head is the reader's own version."""
    by_name, versions = pg_memory.key_heads_by_name, pg_memory.head_versions_at_keys

    def shadowed(r: dict[str, Any]) -> bool:
        return (r["namespace"], r["memory_key"]) == (SHADOW, "m")

    async def heads_by_name(*args: Any, **kwargs: Any) -> dict[Any, dict[str, Any]]:
        heads = await by_name(*args, **kwargs)
        return {key: r for key, r in heads.items() if not shadowed(r)}

    async def heads_with_undelivered(
        org: str, namespace: str, ids: Any, kept_sets: Any, *, scope: Any
    ) -> list[dict[str, Any]]:
        calls.append("heads_with_undelivered")
        kept = {"label_set_id": THEIRS[0], "version": _KEPT_VERSION, "undelivered": [_OWED_KEPT]}
        return [r | kept for r in await _stored(ch) if shadowed(r) and THEIRS[0] in kept_sets]

    async def head_versions_at_keys(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        rows = await versions(*args, **kwargs)
        return [r | {"version": _KEPT_VERSION} if shadowed(r) else r for r in rows]

    monkeypatch.setattr(pg_memory, "key_heads_by_name", heads_by_name)
    monkeypatch.setattr(pg_memory, "heads_with_undelivered", heads_with_undelivered)
    monkeypatch.setattr(pg_memory, "head_versions_at_keys", head_versions_at_keys)


async def test_a_key_another_person_keeps_a_high_version_of_is_listed_under_a_people_tag(
    clickhouse: Any,
) -> None:
    """Under a tag filter that names a people tag, a key held in the shadow alone whose
    version at the time asked is the reader's own kept version, carrying the tag, beside
    another person's kept version after that time that is `high`, below the reader's own
    head today. A read by key leaves the other person's kept version out, so the key is
    not `high` for the reader; the list lists it as in the namespace without that
    version, with the same statements. Fails when the statement that names the keys
    reads whether a key is `high` under a name over every version there, the other
    person's kept version too: it names no key."""
    tags = ("decision:owner:k1",)
    mine = replace(_MINE, tags=tags)
    theirs = _Version(SHADOW, "m", THEIRS, _HIDDEN_TEXT, 0.05, at=_LATER, sensitivity="high")
    asked = {"world_time": False, "reader": _KEEPER, "tags": tags}
    key, page, sent = await _key_and_listed(
        clickhouse, (mine, theirs, replace(mine, at=_TODAY)), **asked
    )
    key_without, page_without, sent_without = await _key_and_listed(
        clickhouse, (mine, replace(mine, at=_TODAY)), **asked
    )
    assert key == key_without
    assert [e["memory_key"] for e in page_without["entries"]] == ["m"]
    assert [e["memory_key"] for e in page["entries"]] == ["m"]
    assert page == page_without
    assert sent == sent_without


async def test_a_key_another_person_keeps_a_high_version_of_counts_as_without_it_under_a_people_tag(
    clickhouse: Any,
) -> None:
    """Under a tag filter that names a people tag, a key held in the shadow alone whose
    version at the time asked is hidden in a label set the reader neither reads nor
    keeps, above the reader's own kept version, which carries the tag, beside another
    person's kept version after that time that is `high`, with a head today the history
    lacks. The statement that names the keys leaves the key out for its hidden deciding
    version, and the list counts it once as `pending`, as in the namespace without the
    kept version, with the same statements. Only about the record alone: about a world
    time the list sends no head filter, so no tag filter is judged. Fails when the
    grouping of the keys that statement leaves out for a hidden version (`heads_behind`)
    reads whether the key is `high` under the shadow over every version there, the other
    person's kept version too: it leaves the key out, and the page counts no gap."""
    tags = ("decision:owner:k1",)
    mine = replace(_MINE, tags=tags)
    unread = _Version(SHADOW, "m", _UNREAD, _HIDDEN_TEXT, 0.05, at=_BETWEEN, tags=tags)
    theirs = _Version(SHADOW, "m", THEIRS, _HIDDEN_TEXT, 0.05, at=_LATER, sensitivity="high")
    heads = (replace(mine, at=_TODAY),)
    asked = {"world_time": False, "reader": _KEEPER}
    key = await _read_key(clickhouse, (mine, unread, theirs), heads, **asked)
    key_without = await _read_key(clickhouse, (mine, unread), heads, **asked)
    page, sent = await _listed(clickhouse, (mine, unread, theirs), heads, tags=tags, **asked)
    page_without, sent_without = await _listed(
        clickhouse, (mine, unread), heads, tags=tags, **asked
    )
    assert key == key_without
    assert page_without["entries"] == []
    assert _gap_count(page_without["coverage"], "pending") == 1
    assert page == page_without
    assert sent == sent_without


async def test_a_kept_version_starting_after_the_world_time_counts_as_without_it(
    clickhouse: Any,
) -> None:
    """About a world time, a key held in the shadow alone whose version at the time asked
    is hidden in a label set the reader neither reads nor keeps and starts by the world
    time, above the reader's own kept version, beside another person's live kept version
    above it that starts after the world time, with a head today the history lacks. The
    statement that names the keys leaves the key out for its hidden deciding version, and
    the list counts it once as `pending`, as in the namespace without the kept version,
    with the same statements. Fails when the grouping of the keys that statement leaves
    out for a hidden version (`heads_behind`) reads the other person's kept version: as
    the newest counted version it starts after the world time, so the grouping judges the
    name by the live versions, admits the reader's, leaves the key out, and the page
    counts no gap."""
    unread = _Version(SHADOW, "m", _UNREAD, _HIDDEN_TEXT, 0.05, at=_BETWEEN)
    theirs = _Version(
        SHADOW, "m", THEIRS, _HIDDEN_TEXT, 0.05, at=_BETWEEN + timedelta(hours=1), valid_at=_LATER
    )
    heads = (_MINE_TODAY,)
    asked = {"world_time": True, "reader": _KEEPER}
    key = await _read_key(clickhouse, (_MINE, unread, theirs), heads, **asked)
    key_without = await _read_key(clickhouse, (_MINE, unread), heads, **asked)
    page, sent = await _listed(clickhouse, (_MINE, unread, theirs), heads, **asked)
    page_without, sent_without = await _listed(clickhouse, (_MINE, unread), heads, **asked)
    assert key == key_without
    assert [e["memory_key"] for e in page_without["entries"]] == ["a", "z"]
    assert _gap_count(page_without["coverage"], "pending") == 1
    assert page == page_without
    assert sent == sent_without
