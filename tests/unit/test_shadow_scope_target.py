"""A reader that judges a derived shadow's (`<ns>~derived`) rows takes the request's label
scope of the shadow's target, under which a shadow's row is kept only where the scope reads
its label set and the target's removals leave it in (`label_scope.admits`). The loader reads
no label set of a reserved name and keys no removal by it, so a scope taken over the
shadow's own name keeps every row the shadow holds. The document readers that judge a
shadow's heads by address (`documents.label_hidden`, `label_judged`, `revision_heads`,
`known_uris`, `admitted_heads`) answer a head of a set the caller does not read as
missing, and outside a request, where the scope is the plain filter of the target, every
shadow head."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope
from server.knowledge.store import documents as documents_repo

ORG, NS = "acme", "docs"
SHADOW = naming.shadow_of(NS)
SHARED, HIDDEN = 8, 7  # the shadow's set the scope reads, and one it does not
CUT = "hr#0:grant"  # a removal entry of the target the caller does not hold
# A head of the set the caller reads; one of a set it does not; one of the set it reads
# that carries the removal it does not hold.
READ, UNREAD, REMOVED = "kb://read.md", "kb://unread.md", "kb://removed.md"
URIS = [READ, UNREAD, REMOVED]

_PLAIN_COLUMNS = re.compile(r"^\s*SELECT\s+([\w\s,]+?)\s+FROM\b", re.IGNORECASE | re.DOTALL)


def _row(uri: str, label: int, removed: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": SHADOW,
        "source_uri": uri,
        "title": "Plan",
        "tags": [],
        "metadata": "{}",
        "content": "text",
        "version": 2,
        "revision": 2,
        "superseded_at": None,
        "label_set_id": label,
        "input_namespaces": ["hr#0"],
        "reach_removed": list(removed),
    }


ROWS = {
    READ: _row(READ, SHARED),
    UNREAD: _row(UNREAD, HIDDEN),
    REMOVED: _row(REMOVED, SHARED, (CUT,)),
}


class _CH:
    """The shadow's `loom.documents` rows by address, each answered with the columns its
    statement selects where it selects plain columns."""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.documents FINAL" in sql, sql
        if params["ns"] != SHADOW:
            return []
        found = [dict(ROWS[u]) for u in params["uris"] if u in ROWS]
        plain = _PLAIN_COLUMNS.match(sql)
        if plain is not None:
            names = [c.strip() for c in plain.group(1).split(",")]
            found = [{c: r[c] for c in names} for r in found]
        elif "text_bytes" in sql:  # a head read without its text (`revision_heads`)
            for row in found:
                row["text_bytes"] = len(row["content"])
                row["deleted"] = row["superseded_at"] is not None
        return found


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, ...] | None]]:
    """A loader that builds what the platform's does: over the target, the shadow's set
    `SHARED` readable and the removal `CUT` not held; over the shadow's own name, which is
    reserved, no set and no removal. The targets of every call it answers."""
    calls: list[tuple[str, ...] | None] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        calls.append(targets)
        if targets is not None and NS in targets:
            return LabelScope(
                targets=targets,
                unheld={NS: (CUT,)},
                shadows={SHADOW: (SHARED,)},
                loaded={SHADOW: frozenset({SHARED, HIDDEN})},
            )
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(documents_repo, "_default_client", _CH)
    yield calls


def test_a_shadow_is_left_out_beyond_its_name_unless_it_is_a_target() -> None:
    """Fails when a scope over the target reads as leaving out no row of its shadow: a read
    that skips the label columns there keeps every row of every set."""
    assert LabelScope(targets=(NS,)).leaves_out(SHADOW)
    assert LabelScope(targets=None).leaves_out(SHADOW)
    assert not LabelScope(targets=(NS,)).leaves_out(NS)
    # The plain filter of a write names the shadow as a target and reads every row of it.
    assert not label_scope.every_row(NS, SHADOW).leaves_out(SHADOW)


async def _hidden() -> set[str]:
    return set(URIS) - await documents_repo.label_hidden(ORG, SHADOW, URIS)


async def _judged() -> set[str]:
    """The heads `label_judged` keeps, each with the label set its row carries."""
    kept, _ = await documents_repo.label_judged(ORG, SHADOW, URIS)
    return {uri for uri, rows in kept.items() if rows[0]["label_set_id"]}


async def _revision_heads() -> set[str]:
    return set(await documents_repo.revision_heads(ORG, SHADOW, URIS))


async def _known() -> set[str]:
    return await documents_repo.known_uris(ORG, SHADOW, URIS)


async def _admitted() -> set[str]:
    return set(await documents_repo.admitted_heads(ORG, SHADOW, URIS))


_READERS: dict[str, Callable[[], Awaitable[set[str]]]] = {
    "label_hidden": _hidden,
    "label_judged": _judged,
    "revision_heads": _revision_heads,
    "known_uris": _known,
    "admitted_heads": _admitted,
}


@pytest.mark.parametrize("reader", list(_READERS))
async def test_a_shadow_head_the_caller_may_not_read_answers_as_missing(
    asked: list[tuple[str, ...] | None], reader: str
) -> None:
    """Fails when a reader of a shadow's heads by address keeps a head whose label set the
    request does not read, or one carrying a removal of the target it does not hold: each
    is judged under the scope of the shadow's target, never of its own name."""
    assert await _READERS[reader]() == {READ}
    assert asked and all(t == (NS,) for t in asked)


@pytest.mark.parametrize("reader", list(_READERS))
async def test_a_capped_shadows_head_is_judged_by_its_entries(
    monkeypatch: pytest.MonkeyPatch, asked: list[tuple[str, ...] | None], reader: str
) -> None:
    """Fails when a reader of a shadow's heads reads a head without its entries: a capped
    shadow's set the loader did not read is judged by them (`label_scope._shadow_admits`),
    so a head of such a set whose entries the request holds is served, and one of a set
    whose entries it does not hold is not."""
    capped = LabelScope(
        targets=(NS,),
        unheld={NS: (CUT,)},
        shadows={SHADOW: ()},
        capped=frozenset({SHADOW}),
        admit=label_scope.AdmitContext(frozenset({"hr#0"})),
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append(targets)
        return capped

    held, other = label_scope.label_identity(["hr#0"], 0), label_scope.label_identity(["ops#0"], 0)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setitem(ROWS, READ, _row(READ, held))
    monkeypatch.setitem(ROWS, UNREAD, {**_row(UNREAD, other), "input_namespaces": ["ops#0"]})
    monkeypatch.setitem(ROWS, REMOVED, _row(REMOVED, held, (CUT,)))
    assert await _READERS[reader]() == {READ}
    assert asked and all(t == (NS,) for t in asked)


@pytest.mark.parametrize("reader", list(_READERS))
async def test_outside_a_request_every_shadow_head_answers_as_missing(
    monkeypatch: pytest.MonkeyPatch, asked: list[tuple[str, ...] | None], reader: str
) -> None:
    """Fails when a reader of a shadow's heads serves one outside a request (a worker, auth
    off, a process with no loader): the scope there is the plain filter of the target,
    which reads no label set of its shadow, so no head of it is kept, whatever set it
    carries. A worker that reads a shadow's heads does not call these readers."""
    monkeypatch.setattr(label_scope, "_loader", None)
    assert await _READERS[reader]() == set()
