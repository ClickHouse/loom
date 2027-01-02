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
head too.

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
from server.core.label_scope import LabelScope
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
from tests.unit.test_past_time_kept_heads_pg import _authority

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
    expires, when its life was first written, and when it is stated to hold until."""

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
        f"('{ORG}', '{v.namespace}', 'a', '-', '-', '{v.key}', 'semantic', '{v.text}',"
        f" {record_bound_ns(v.at)}, {set_id}, {list(entries)}, {list(v.removed)},"
        f" {_at(v.created)}, {_at(v.at)}, '{uuid.uuid5(uuid.NAMESPACE_URL, v.key)}',"
        f" {_at(v.valid_at)}, {_at(v.at if v.deleted else None)}, '{v.status}', '{v.sha}',"
        f" '{v.sensitivity}', {list(v.tags)}, {_at(v.at if v.redaction else None)},"
        f" '{v.redaction}', {_at(v.expires_at)}, {_at(v.valid_to)})"
    )


def _embedding(v: _Version) -> str:
    set_id, _ = v.label
    return (
        f"('{ORG}', '{v.namespace}', 'a', '-', '-', '{v.key}', 'semantic', 'private',"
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
) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    """What a search under `reader`'s scope at the time asked, about the record alone or
    about `world` as a world time too, answers over a namespace where the key `m` holds
    the versions `history` and, when that holds a version, the head today `current`
    (`_CURRENT` by default) above them, and the statements the request counted."""
    held = (*history, current or _CURRENT) if history else ()
    ch = clickhouse(_setup(held, _heads(held)), reader)
    times = {"known_as_of": _ASKED} | ({"as_of": world} if world_time else {})
    input = MemorySearchInput(org=ORG, namespace=NS, query=_QUERY, **times)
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


# The reader's own kept version of `m` in the shadow, written before the time asked, and
# its later write there, the head today.
_MINE = _Version(SHADOW, "m", MINE, "harbor crane mike, mine", 0.2)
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
