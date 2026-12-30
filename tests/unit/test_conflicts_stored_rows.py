"""conflicts.list reads each row beside its listing by the namespace its row is stored in,
on clickhouse-local against the real tables.

A labelled row is stored in its target's derived shadow (`naming.shadow_of`), and a
person's kept version there shares the shared row's identity and memory id. Each listed
row takes the value and the trust fields of its own stored row: a kept version and the
shared one beside it each answer their own, and a row the caller may not read (another
person's kept version of the same id, a version only an open publication request lets in,
a decision record of a label set the caller does not read, the review records of an
earlier version of a shadow row's id under another label set, of the same text) moves no
field and no statement.

The world: `d1` holds a shared decision in `n`, attested by a person at its content, and
the caller's kept version of it in the shadow under set 7, with the same id and version,
which the caller confirmed there. `d4` holds a shared decision beside another person's kept version
under set 8, with the same id and version, attested and confirmed by that person, and
`d6` one beside a version of set 9, with the same id and version, that an open publication
request names. The namespace's decision record of each key names its owner; the shadow
holds a record of `d1` under set 8 naming another owner, and the history of the kept
`d1`'s id there holds an earlier version of the same text under set 8 that another person
marked wrong. Every row is a conflicted decision of one writer.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import shadow_of
from server.core.secrets_at_rest import open_sealed
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_conflicts import ConflictsListInput, ConflictsListOutput
from server.memory.app import conflicts_ops, decision_trust
from server.memory.domain import conflict_page
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_SHADOW = shadow_of("n")
# The content hashes the rows store: the shared rows', each kept version's.
_SHARED, _KEPT, _OTHERS, _ASKED = "a" * 64, "b" * 64, "e" * 64, "f" * 64
_ANA, _BEN, _MAL = "human:ana@acme.com", "human:ben@acme.com", "human:mal@acme.com"


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _row(
    key: str,
    n: int,
    value: str,
    sha: str,
    *,
    namespace: str = "n",
    label: int = 0,
    verified_by: str = "",
    version: int = 0,
    session: str = "-",
) -> str:
    """The conflicted decision `key` of the writer `bot` in `session` with the id `_id(n)`
    at `version` (by default `n`), stored in `namespace` under the label set `label`,
    holding `value` with the hash `sha`, attested by `verified_by` at that hash when one is
    named."""
    entries = "['r1#0']" if label else "[]"
    verified = sha if verified_by else ""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, version, status, content_sha256, actor, verified_by, "
        "verified_sha256, label_set_id, input_namespaces, source_class, created_at, "
        "updated_at) "
        f"VALUES ('o', '{namespace}', 'bot', '-', '{session}', '{key}', '{_id(n)}', 'decision', "
        f"'\"{value}\"', {version or n}, 'conflicted', '{sha}', 'agent:bot', '{verified_by}', "
        f"'{verified}', {label}, {entries}, 'asserted', '2026-01-01 00:00:00', "
        "'2026-01-01 00:00:00')"
    )


def _record(key: str, owner: str, *, namespace: str = "n", label: int = 0) -> str:
    """The active decision record of `key` by the writer `bot`, naming `owner` as stated,
    stored in `namespace` under the label set `label`."""
    entries = "['r1#0']" if label else "[]"
    body = f'{{"outcome": "ship", "owner": "{owner}", "owner_basis": "stated"}}'
    return (
        "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name, "
        "memory_key, identity_agent, user_id, session_id, record_json, status, version, "
        "label_set_id, input_namespaces) VALUES "
        f"(generateUUIDv4(), 'o', '{namespace}', generateUUIDv4(), 'decision', '{key}', "
        f"'bot', '-', '-', '{body}', 'active', 1, {label}, {entries})"
    )


def _review(
    key: str,
    n: int,
    actor: str,
    sha: str,
    *,
    namespace: str,
    version: int,
    action: str = "confirm",
) -> str:
    """`actor`'s review `action` of the decision `key` of the writer `bot` with the id
    `_id(n)` stored in `namespace`, made on its `version` holding `sha`: a record names the
    row key it was made on, as a review stores it."""
    return (
        "INSERT INTO loom.decision_reviews (org, namespace, memory_id, at, review_id, agent, "
        "memory_key, action, via, actor, participant, sha256_before, sha256_after, "
        "reviewed_version, note) "
        f"VALUES ('o', '{namespace}', '{_id(n)}', '2026-01-02 00:00:00', "
        f"'rv{n}-{actor}', 'bot', '{key}', '{action}', 'decision.review', '{actor}', 1, '{sha}', "
        f"'{sha}', {version}, 'checked')"
    )


def _version(key: str, n: int, version: int, sha: str, *, label: int) -> str:
    """A version of the decision `key` with the id `_id(n)` in the shadow's history, at
    `version` under the label set `label`, holding the hash `sha`."""
    return (
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, memory_type, value, version, content_sha256, label_set_id, "
        "input_namespaces) "
        f"VALUES ('o', '{_SHADOW}', 'bot', '-', '-', '{key}', '{_id(n)}', 'decision', '\"v\"', "
        f"{version}, '{sha}', {label}, ['r1#0'])"
    )


# The kept `d1`'s history in the shadow: its version, as the projection of its row stores
# it, which a Postgres authority's projection may not have stored yet.
_KEPT_VERSION = _version("d1", 1, 2, _KEPT, label=7)
# What the caller reads: the shared rows, its own kept version of `d1` with its history
# and its confirmation, and the records of the namespace.
_VISIBLE = (
    _row("d1", 1, "Ship on Friday", _SHARED, verified_by=_BEN, version=2),
    _row("d1", 1, "Ship on Monday", _KEPT, namespace=_SHADOW, label=7, version=2),
    _KEPT_VERSION,
    _review("d1", 1, _ANA, _KEPT, namespace=_SHADOW, version=2),
    _row("d4", 5, "Freeze on Monday", _SHARED),
    _row("d6", 6, "Hire in March", _SHARED),
    _record("d1", "Ana Ruiz"),
    _record("d4", "Ana Ruiz"),
    _record("d6", "Ana Ruiz"),
)
# What the caller may not read: another person's kept version of `d4`, with the shared
# row's id and version, attested and confirmed by that person, the version of `d6` an open
# publication request names, attested by its writer, a record of `d1` in the shadow
# under the other person's set, and an earlier version of the kept `d1`'s id under that
# set, holding the same text, which that person marked wrong.
_HIDDEN = (
    _version("d1", 1, 1, _KEPT, label=8),
    _review("d1", 1, _MAL, _KEPT, namespace=_SHADOW, version=1, action="reject"),
    _row("d4", 5, "Freeze on Friday", _OTHERS, namespace=_SHADOW, label=8, verified_by=_MAL),
    _review("d4", 5, _MAL, _OTHERS, namespace=_SHADOW, version=5),
    _row("d6", 6, "Hire in May", _ASKED, namespace=_SHADOW, label=9, verified_by=_MAL),
    _record("d1", "Mal Hidden", namespace=_SHADOW, label=8),
)
# The open publication request the caller holds: the version of `d6` under set 9.
_REQUESTED = RequestedRow(_id(6), 9, _ASKED, "n")


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reader of `n` whose label scope reads set 7 of the shadow and not set 8, who
    holds an open publication request for `_REQUESTED`, with no read scope, and trust reads
    unbounded in time: clickhouse-local answers slower than a review queue's 40 ms
    budget."""
    scope = LabelScope(
        targets=("n",),
        shadows={_SHADOW: (7,)},
        loaded={_SHADOW: frozenset({7, 8, 9})},
        requested={_SHADOW: (_REQUESTED,)},
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    async def unbounded(read: Any, timeout_s: float | None) -> Any:
        return await read

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(conflicts_ops, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(decision_trust, "_bounded", unbounded)


class _Trust:
    """`trust_fields` as the page reads it, each call's rows kept as (stored namespace,
    memory id) in `calls`."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.calls: list[list[tuple[str, str]]] = []

    async def __call__(self, org: str, rows: Any, **kw: Any) -> Any:
        self.calls.append([(str(r["namespace"]), str(r["memory_id"])) for r in rows])
        return await self.real(org, rows, **kw)


@pytest.fixture
def trust(monkeypatch: pytest.MonkeyPatch) -> _Trust:
    spy = _Trust(decision_trust.trust_fields)
    monkeypatch.setattr(decision_trust, "trust_fields", spy)
    return spy


class _RecordedCH(KeptCH):
    """A `KeptCH`, which answers a DateTime column as the driver does, that keeps each
    statement, its parameters and its answer."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.answers: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        self.answers.append((sql, dict(params or {}), rows))
        return rows


def _tables(monkeypatch: pytest.MonkeyPatch, path: Path, *rows: str) -> _RecordedCH:
    """The tables holding `rows`, kept under `path`, as the client every read takes."""
    path.mkdir()
    ch = _RecordedCH(
        path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("memory_records"),
        ddl("decision_reviews"),
        *rows,
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


def _run(
    monkeypatch: pytest.MonkeyPatch, path: Path, *rows: str
) -> tuple[ConflictsListOutput, _RecordedCH]:
    """`conflicts.list` of `n` over the tables holding `rows`, kept under `path`, with
    every statement it sent."""
    ch = _tables(monkeypatch, path, *rows)
    inp = ConflictsListInput(org="o", namespace="n", limit=10)
    return asyncio.run(conflicts_ops.handle_conflicts_list(inp)), ch


def _paged(
    monkeypatch: pytest.MonkeyPatch, path: Path, *rows: str, start: dict[str, Any] | None = None
) -> tuple[list[dict[str, Any]], _RecordedCH]:
    """Every page of `conflicts.list` of `n` over the tables holding `rows`, one row a
    page, from the cursor fields `start` (unset, the first page), as a client reads them:
    each answer as its JSON, its row cursor as it opens (each sealing of one position
    differs), each next page asked with the cursor fields the page before answered. With
    every statement sent."""
    ch = _tables(monkeypatch, path, *rows)
    pages: list[dict[str, Any]] = []
    cursor: dict[str, Any] = dict(start or {})
    while len(pages) < 10:
        inp = ConflictsListInput.model_validate(
            {"org": "o", "namespace": "n", "limit": 1, **cursor}
        )
        page = asyncio.run(conflicts_ops.handle_conflicts_list(inp)).model_dump(mode="json")
        sealed = page.get("next_row_cursor")
        opened = sealed and open_sealed(conflict_page.SEAL_PURPOSE, sealed)
        pages.append({**page, "next_row_cursor": opened})
        if page["next_before_version"] is None:
            break
        cursor = {
            "before_version": page["next_version_cursor"],
            "row_cursor": page.get("next_row_cursor"),
        }
    return pages, ch


def _listed(pages: list[dict[str, Any]]) -> list[tuple[str, Any]]:
    """Each row the pages served, as its key and value, in the order served."""
    return [(r["memory_key"], r["value"]) for page in pages for r in page["rows"]]


def _served(out: ConflictsListOutput) -> list[tuple[str, Any, str, str, str]]:
    """Each served row's key, value, confirmation state, confirming people and owner."""
    return sorted(
        (
            r.memory_key,
            r.value,
            str(r.confirmation and r.confirmation.state),
            ",".join(b.actor for b in (r.confirmation.by if r.confirmation else [])),
            str(r.owner),
        )
        for r in out.rows
    )


def test_a_kept_version_and_the_shared_one_each_take_their_own_value_and_trust_fields(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust, tmp_path: Path
) -> None:
    """The shared `d1`, attested by a person, and the caller's kept version of it, with
    one id and version, which the caller confirmed: each row is served its own value and
    confirmation, and the decision's record names the owner of both. Fails when the value
    fetch matches a row by id and version alone, which serves both rows one value, when
    the trust read names every row by the target, which serves the kept version the
    shared row's confirmation, or when it reads both in one call, where one id's fields
    serve both."""
    out, _ = _run(monkeypatch, tmp_path / "page", *_VISIBLE)
    assert _served(out) == [
        ("d1", "Ship on Friday", "confirmed", "human:ben@acme.com", "Ana Ruiz"),
        ("d1", "Ship on Monday", "confirmed", "human:ana@acme.com", "Ana Ruiz"),
        ("d4", "Freeze on Monday", "unconfirmed", "", "Ana Ruiz"),
        ("d6", "Hire in March", "unconfirmed", "", "Ana Ruiz"),
    ]
    for call in trust.calls:
        ids = [mid for _ns, mid in call]
        assert len(ids) == len(set(ids)), call
    read = {row for call in trust.calls for row in call}
    assert read == {("n", _id(1)), (_SHADOW, _id(1)), ("n", _id(5)), ("n", _id(6))}


def test_a_row_the_caller_may_not_read_changes_no_field_or_statement(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust, tmp_path: Path
) -> None:
    """The page with the hidden rows and without them: the same rows with the same values
    and trust fields, and the same statements with the same parameters, so nothing in the
    answer or its cost tells a hidden row is there. Fails when the value fetch serves the
    shared `d4` the hidden kept version's value or the shared `d6` the requested
    version's, when a requested version is listed or read beside the page, or when the
    kept version's record is read under the shadow's own name, whose scope admits every
    row of the shadow and serves it the owner a hidden record names, or when the kept
    version folds the review records of every version of its id under the shadow, or of
    each one holding its text, which serves it the mark another person left on an earlier
    version of the same text under a set the caller does not read."""
    without, ch_without = _run(monkeypatch, tmp_path / "without", *_VISIBLE)
    calls_without = list(trust.calls)
    trust.calls.clear()
    held, ch_held = _run(monkeypatch, tmp_path / "held", *_VISIBLE, *_HIDDEN)
    assert held.model_dump() == without.model_dump()
    assert [(s, p) for s, p, _ in ch_held.answers] == [(s, p) for s, p, _ in ch_without.answers]
    assert trust.calls == calls_without
    assert "Mal Hidden" not in str(held.model_dump())


def test_a_kept_version_read_on_its_writer_s_own_rows_folds_the_records_of_its_version(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust, tmp_path: Path
) -> None:
    """A writer who reads set 7 on its own rows alone (`LabelScope.own_only`): the page
    serves its kept `d1`, while a read of the shadow's history, a table that names no
    writer, leaves that set out. The writer's confirmation of the version it is served
    folds. Fails when a record counts only on a version the label scope admits in the
    history."""
    scope = LabelScope(
        targets=("n",),
        own_only={_SHADOW: frozenset({7})},
        own_actor="agent:bot",
        loaded={_SHADOW: frozenset({7, 8, 9})},
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return replace(scope, targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    out, _ = _run(monkeypatch, tmp_path / "page", *_VISIBLE)
    assert ("d1", "Ship on Monday", "confirmed", _ANA, "Ana Ruiz") in _served(out)


def test_a_page_boundary_between_two_rows_of_one_version_lists_each_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Rows that share a version: `d4` in two sessions and `d6` at one, the shared `d1`
    and the caller's kept version of it, which hold one id, at another. Read one row a
    page, every row is listed exactly once, newest version first and, within a version,
    by writer, session and key, a key's row in the namespace's own before its shadow's.
    Fails when the cursor is the version alone, where the page after a boundary inside a
    version starts below it and never lists the rest of it."""
    batch = (
        _row("d4", 5, "Freeze on Monday", _SHARED, version=3),
        _row("d4", 7, "Freeze on Friday", _SHARED, version=3, session="s2"),
        _row("d6", 6, "Hire in March", _SHARED, version=3),
        _row("d1", 1, "Ship on Friday", _SHARED, verified_by=_BEN, version=2),
        _row("d1", 1, "Ship on Monday", _KEPT, namespace=_SHADOW, label=7, version=2),
    )
    pages, _ = _paged(monkeypatch, tmp_path / "pages", *batch)
    assert _listed(pages) == [
        ("d4", "Freeze on Monday"),
        ("d6", "Hire in March"),
        ("d4", "Freeze on Friday"),
        ("d1", "Ship on Friday"),
        ("d1", "Ship on Monday"),
    ]
    assert pages[-1]["next_before_version"] is None


def test_a_row_the_caller_may_not_read_moves_no_page_boundary_or_cursor(
    monkeypatch: pytest.MonkeyPatch, trust: _Trust, tmp_path: Path
) -> None:
    """Read one row a page, with the hidden rows and without them: the same pages, the
    same cursors and the same statements with the same parameters. Another person's kept
    `d4` shares the shared row's id and version, so it would sit at a page boundary inside
    that version. Fails when a cursor names or is cut at a row the caller may not read."""
    without, ch_without = _paged(monkeypatch, tmp_path / "without", *_VISIBLE)
    calls_without = list(trust.calls)
    trust.calls.clear()
    held, ch_held = _paged(monkeypatch, tmp_path / "held", *_VISIBLE, *_HIDDEN)
    assert held == without
    assert [(s, p) for s, p, _ in ch_held.answers] == [(s, p) for s, p, _ in ch_without.answers]
    assert trust.calls == calls_without
    assert sorted(_listed(held)) == [
        ("d1", "Ship on Friday"),
        ("d1", "Ship on Monday"),
        ("d4", "Freeze on Monday"),
        ("d6", "Hire in March"),
    ]


def _at(key: str, namespace: str) -> dict[str, str]:
    """Where a page stops at the row of `key` of the writer `bot` with no user or session,
    stored in `namespace`; with no key, a position of empty texts, which no page answers."""
    who = {"agent": "bot", "user_id": "-", "session_id": "-"} if key else {}
    blank = dict.fromkeys(("agent", "user_id", "session_id"), "")
    return {**blank, **who, "memory_key": key, "namespace": namespace}


@pytest.mark.parametrize(
    ("version", "at", "listed"),
    [
        (
            6,
            _at("d6", "n"),
            [("d4", "Freeze on Monday"), ("d1", "Ship on Friday"), ("d1", "Ship on Monday")],
        ),
        (5, _at("d4", "n"), [("d1", "Ship on Friday"), ("d1", "Ship on Monday")]),
        (
            6,
            _at("", _SHADOW),
            [
                ("d6", "Hire in March"),
                ("d4", "Freeze on Monday"),
                ("d1", "Ship on Friday"),
                ("d1", "Ship on Monday"),
            ],
        ),
    ],
)
def test_any_row_position_reads_only_rows_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
    trust: _Trust,
    tmp_path: Path,
    version: int,
    at: dict[str, str],
    listed: list[tuple[str, str]],
) -> None:
    """A position just before a row the caller may not read, the shadow row of a key
    after its row in the namespace's own (the requested `d6` at 6, another person's kept
    `d4` at 5), and one of empty texts in the shadow, which no page answers: the pages from
    it list the rows the caller reads after it, and are the same, with the same cursors,
    statements and trust reads, with the hidden rows and without them. Fails when a
    position reads past the caller's label scope."""
    forged = conflict_page.row_cursor({**at, "version": version}, "n")
    start = {"before_version": version, "row_cursor": forged}
    without, ch_without = _paged(monkeypatch, tmp_path / "without", *_VISIBLE, start=start)
    calls_without = list(trust.calls)
    trust.calls.clear()
    held, ch_held = _paged(monkeypatch, tmp_path / "held", *_VISIBLE, *_HIDDEN, start=start)
    assert held == without
    assert [(s, p) for s, p, _ in ch_held.answers] == [(s, p) for s, p, _ in ch_without.answers]
    assert trust.calls == calls_without
    assert _listed(held) == listed
