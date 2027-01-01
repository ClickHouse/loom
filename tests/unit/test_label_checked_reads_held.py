"""Reads that take rows a label can hide and judge them after, each holding the request's
store figures back before its first counted statement, decided by the caller's scope and
the org, never by what the read finds: the heads an erasure preview's added documents, its
listing and a person export serve (`speaker_documents.served_heads`), the heads a
namespace-wide proposal's citations are judged on (`citations.first_unshared`), a
declassification (`governance.declassify`), a labelled list (`governance.labelled_list`)
and the worklist's `labelled_output` items (`labelled_list.labelled_outputs_waiting`).

A head of the target that carries a removal the caller does not hold answers as no head,
but the statement that read it counted its row and bytes; a declassification's selection
and a labelled list's page read every row of the shadows they name, since their condition
on the label columns prunes nothing by the tables' sort keys, and list or count only the
rows that carry the label they review. So a scope whose condition reads a label column
holds the figures back (`request_work.withhold_store_parts_under`), and under the plain
filter, and for a read that takes rows whatever its caller reads, the org decides
(`request_work.withhold_store_parts_in`). An org with no label set and no removal entry
keeps its figures.

A defect these fail on: any of these reads sending a counted statement, ClickHouse or
Postgres, before the request holds its figures back under a scope that reads a label set
or leaves rows out by their removals, or, under the plain filter, in an org that may hold a
labelled row; holding them in an org that holds none; and a declassification's selection
whose rows read do not grow with a shadow row it does not return.
"""

from __future__ import annotations

import dataclasses
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from server.auth import authz, namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts, ReviewNames
from server.core import ch as ch_module
from server.core import diagnostics, label_scope, pg, request_work, set_ids
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.knowledge.api.models_citations import Citation
from server.knowledge.app import citations, copy_freshness, speaker_documents
from server.knowledge.store import documents, pg_documents
from server.memory.api.models_declassify import (
    GovernanceDeclassifyInput,
    GovernanceLabelledListInput,
)
from server.memory.app import declassify, labelled_list
from server.memory.store import declassify as declassify_store
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
LABEL = "legal"
URI = "kb/plan.md"
WITHHELD = "drive"
DECLASSIFY = declassify.handle_governance_declassify.__wrapped__  # type: ignore[attr-defined]
LABELLED_LIST = labelled_list.handle_governance_labelled_list.__wrapped__  # type: ignore[attr-defined]

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry a removal the reader does not hold, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: ("other",)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))
SCOPES = {"reads a set": READS_A_SET, "leaves removed rows out": LEAVES_REMOVED_OUT}


@dataclass
class _Sent:
    """Each statement sent, ClickHouse or Postgres: whether the request held its store
    figures back as it was sent, and whether it ran as private work, which counts in no
    figure (`diagnostics.codes_only`)."""

    statements: list[tuple[str, bool, bool]] = field(default_factory=list)

    def note(self, store: str) -> None:
        self.statements.append(
            (store, request_work.store_parts_withheld(), diagnostics.codes_only())
        )

    def counted(self) -> list[tuple[str, bool]]:
        return [(store, held) for store, held, private in self.statements if not private]


@dataclass
class _HeldCH(RecordingCH):
    """A recording client that notes each statement in `sent` before it answers."""

    sent: _Sent = field(default_factory=_Sent)

    def _read(self, kind: str, sql: str, params: Any, *args: Any, **kw: Any) -> Any:
        self.sent.note("ch")
        return super()._read(kind, sql, params, *args, **kw)


Read = Callable[[], Awaitable[Any]]


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], list[str]]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    def install(possible: bool) -> list[str]:
        async def check(org: str) -> bool:
            asked.append(org)
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)
        return asked

    return install


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], _HeldCH]:
    """Each reader's world under one authority, every client noting its statements: the
    documents' ClickHouse client and the Postgres heads; the clients the declassification
    and the labelled lists read through, a native withhold in NS, so a check of an address
    there sends the documents' tags read; a caller who reads and holds the declassify role
    of every namespace; and one label set of the shadow naming the label namespace, whose
    target asks for review."""

    def install(postgres: bool) -> _HeldCH:
        client = _HeldCH(strict=False)
        client.on(
            "loom.label_sets",
            [{"namespace": SHADOW, "label_set_id": 7, "input_namespaces": [f"{LABEL}#0"]}],
        )

        async def heads(*_: Any, **__: Any) -> dict[str, Any]:
            client.sent.note("pg")
            return {}

        async def fetch_rows(*_: Any, **__: Any) -> list[Any]:
            client.sent.note("pg")
            return []

        async def withheld_for(org: str, pairs: Any, *, ch: Any = None) -> Any:
            return copy_freshness.Withheld(org=ORG, tagged=frozenset({(NS, WITHHELD)}))

        async def allowed(*_: Any, **__: Any) -> bool:
            return True

        async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
            return {n: NamespaceLabelFacts() for n in names}

        async def review_names(org: str) -> ReviewNames:
            return ReviewNames(
                label_namespaces=frozenset({LABEL}),
                shadowed=frozenset({NS}),
                review=frozenset({NS}),
            )

        monkeypatch.setattr(pg, "enabled", lambda: postgres)
        monkeypatch.setattr(documents, "_default_client", lambda: client)
        monkeypatch.setattr(pg_documents, "heads", heads)
        monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
        monkeypatch.setattr(ch_module, "get_client", lambda: client)
        monkeypatch.setattr(copy_freshness, "withheld_for", withheld_for)
        monkeypatch.setattr(declassify, "refuse_bots", lambda: None)
        monkeypatch.setattr(declassify, "authorize_drop", allowed)
        monkeypatch.setattr(labelled_list, "refuse_bots", lambda: None)
        monkeypatch.setattr(labelled_list, "declassifies", allowed)
        monkeypatch.setattr(namespace_labels, "facts", facts)
        monkeypatch.setattr(authz, "row_reach", allowed)
        monkeypatch.setattr(declassify, "declassifies", allowed)
        monkeypatch.setattr(labelled_list, "is_bot", lambda: False)
        monkeypatch.setattr(namespace_labels, "review_names", review_names)
        return client

    return install


async def _added_documents() -> Any:
    return await speaker_documents.served_heads(ORG, NS, [URI])


async def _citations() -> Any:
    cited = Citation.model_validate({"ref": {"key": URI, "version": 1}, "quote": "the plan holds"})
    return await citations.first_unshared(ORG, NS, [cited])


async def _declassify() -> Any:
    asked = GovernanceDeclassifyInput(org=ORG, namespace=NS, run="r1", drop_namespaces=[LABEL])
    return await DECLASSIFY(asked)


async def _declassify_review() -> Any:
    asked = GovernanceDeclassifyInput(org=ORG, namespace=NS, run="r1", reviewed=True)
    return await DECLASSIFY(asked)


async def _labelled_rows() -> Any:
    return await LABELLED_LIST(GovernanceLabelledListInput(org=ORG, namespace=LABEL, view="rows"))


async def _labelled_output_items() -> Any:
    return await labelled_list.labelled_outputs_waiting(ORG, LABEL, 10, None)


# Each reader that judges by the request's scope of its target.
BY_SCOPE: dict[str, Read] = {
    "erasure preview's added documents": _added_documents,
    "namespace-wide proposal's citations": _citations,
}
# Each reader that takes rows whatever its caller reads: the org decides.
BY_ORG: dict[str, Read] = {
    "declassification": _declassify,
    "declassification's review": _declassify_review,
    "labelled list's rows": _labelled_rows,
    "labelled output worklist items": _labelled_output_items,
}
AUTHORITIES = pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _counted(client: _HeldCH, read: Read) -> list[tuple[str, bool]]:
    """The counted statements `read` sent inside a request, each with whether the request
    held its figures back as it was sent."""
    with _request():
        await read()
    counted = client.sent.counted()
    assert counted, "the read sent no counted statement"
    return counted


@AUTHORITIES
@pytest.mark.parametrize("name", sorted(BY_SCOPE))
@pytest.mark.parametrize("scope", sorted(SCOPES))
async def test_a_read_judged_by_a_scope_that_leaves_rows_out_holds_before_it_reads(
    name: str,
    scope: str,
    postgres: bool,
    world: Callable[[bool], _HeldCH],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The scope alone decides: the org is not asked for it."""
    client = world(postgres)
    scope_of(SCOPES[scope])
    asked = org_labels(False)
    counted = await _counted(client, BY_SCOPE[name])
    assert all(held for _store, held in counted), counted
    assert asked == []


@AUTHORITIES
@pytest.mark.parametrize("name", sorted(BY_SCOPE))
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_judged_under_the_plain_filter_holds_where_labels_may_be(
    name: str,
    possible: bool,
    postgres: bool,
    world: Callable[[bool], _HeldCH],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """The plain filter of the target names no shadow, but once the parts merge a granule
    at the edge of the target's rows can hold rows of a derived shadow sorted beside it:
    the org decides, before the first statement. In an org with no label set and no
    removal entry every statement keeps its figures."""
    client = world(postgres)
    scope_of(PLAIN)
    asked = org_labels(possible)
    counted = await _counted(client, BY_SCOPE[name])
    assert [held for _store, held in counted] == [possible] * len(counted), counted
    assert set(asked) == {ORG}


@AUTHORITIES
@pytest.mark.parametrize("name", sorted(BY_ORG))
@pytest.mark.parametrize("scope", ["reads a set", "plain"])
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
async def test_a_read_whatever_the_caller_reads_holds_where_labels_may_be(
    name: str,
    scope: str,
    possible: bool,
    postgres: bool,
    world: Callable[[bool], _HeldCH],
    scope_of: Callable[[LabelScope], None],
    org_labels: Callable[[bool], list[str]],
) -> None:
    """A declassification's selection and a labelled list's reads take every row of the
    names they read, whatever the caller's scope, and a declassification's review, which
    reads the target's audit rows, is held to the same check at the handler's entry: the
    org decides, before the first statement, under any scope."""
    client = world(postgres)
    scope_of(READS_A_SET if scope == "reads a set" else PLAIN)
    asked = org_labels(possible)
    counted = await _counted(client, BY_ORG[name])
    assert [held for _store, held in counted] == [possible] * len(counted), counted
    assert ORG in asked


def _memory_row(namespace: str, key: str, entries: list[str]) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, label_set_id, input_namespaces, derived_from_run, status, "
        "memory_type) VALUES "
        f"('{ORG}', '{namespace}', 'a', '-', '-', '{key}', generateUUIDv4(), '{key} text', 1, "
        f"{set_ids.set_id(tuple(entries))}, {entries}, 'r1', 'active', 'fact')"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_declassification_reads_shadow_rows_it_does_not_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Why the declassification holds its figures back: its selection of memory rows, run
    on clickhouse-local over the production table, answers the same row and reads one
    more row beside a shadow row of a label set that names no dropped namespace, which it
    neither lists nor counts, each insert a part of its own."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    client = RecordingCH(strict=False)
    monkeypatch.setattr(ch_module, "get_client", lambda: client)
    await declassify_store.select(
        ORG,
        NS,
        declassify_store.Selector(run="r1"),
        entries=[f"{LABEL}#0"],
        removals=[],
        cap=10,
    )
    call = next(c for c in client.calls if "FROM loom.memory FINAL" in c.sql)
    selected = _memory_row(SHADOW, "selected", [f"{LABEL}#0"])
    hidden = _memory_row(SHADOW, "hidden", ["other#0"])
    answers, read = {}, {}
    for case, rows in {"alone": [selected], "beside a hidden row": [selected, hidden]}.items():
        with tempfile.TemporaryDirectory() as path:
            answer, read[case] = rows_read(
                call.sql, call.params, path=Path(path), setup=[ddl("memory"), *rows]
            )
        answers[case] = [r["memory_key"] for r in answer]
    assert answers["alone"] == answers["beside a hidden row"] == ["selected"]
    assert read["beside a hidden row"] > read["alone"], read
