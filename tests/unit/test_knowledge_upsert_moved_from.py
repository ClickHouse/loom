"""`handle_knowledge_upsert` with `moved_from`: a write at an address that holds no live
document takes the sticky columns of the live document it replaces under another
address, a live document at the address keeps its own, and a row that is not a live
document of the write's org and namespace is refused before anything is read.

The real handler runs over the in-memory store of the write tests, called as the
repository documents leg calls it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.code.app.index import repo_documents as leg
from server.knowledge.api.models_knowledge import KnowledgeDeleteInput, KnowledgeUpsertInput
from server.knowledge.app import writes as kh
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import STICKY_COLUMNS, DocumentRow
from tests.unit.test_knowledge_write_claims import _Claimed

pytestmark = pytest.mark.asyncio

# One file's address under the id its repository held before, and under the one it holds.
FORMER = "repo-doc:0a1b2c3d4e:docs/runbook.md"
NEW = "repo-doc:5f6a7b8c9d:docs/runbook.md"
_SET_AT = datetime(2026, 1, 2, 3, 4, 5)
_PASSAGE = "ab" * 32
_PROTECTED = {
    "protected_by": "human:alice@example.com",
    "protected_at": _SET_AT,
    "protected_channel": "http",
}
# What a person or an agent sets on a document, by setting.
_SETTINGS: dict[str, dict[str, Any]] = {
    "check": {"check_off": 1},
    "auto_anchors": {"auto_anchors_off": 1},
    "protection": _PROTECTED,
    "hidden_text": {
        "hidden_visible": [_PASSAGE],
        "hidden_visible_by": "human:alice@example.com",
        "hidden_visible_at": _SET_AT,
        "hidden_reviewed": [_PASSAGE],
    },
}
_EVERY = {column: value for columns in _SETTINGS.values() for column, value in columns.items()}
assert set(_EVERY) == set(STICKY_COLUMNS)


def _settings_of(doc: DocumentRow) -> dict[str, Any]:
    return {c: getattr(doc, c) for c in STICKY_COLUMNS}


async def _write(uri: str, text: str = "Restart the worker.", **kw: Any) -> Any:
    """A file's text written at `uri`, as the documents leg writes it."""
    body = KnowledgeUpsertInput(
        org="o",
        namespace="n",
        source_uri=uri,
        content=f"# Runbook\n\n{text}\n",
        title="Runbook",
        source_class="imported",
    )
    with leg._as_pipeline():
        return await kh.handle_knowledge_upsert(
            body, duplicate_hints=False, review_route="internal:repo-documents", **kw
        )


async def _stored(store: _Claimed, uri: str, **columns: Any) -> DocumentRow:
    """The leg's live document at `uri`, holding `columns`."""
    await _write(uri)
    store.documents[uri] = store.documents[uri].model_copy(update=columns)
    return store.documents[uri]


async def _deleted(store: _Claimed, uri: str, **columns: Any) -> DocumentRow:
    """A deleted document of the leg at `uri`, holding `columns`."""
    await _stored(store, uri, **columns)
    with leg._as_pipeline():
        out = await kh.handle_knowledge_delete(
            KnowledgeDeleteInput(org="o", namespace="n", source_uri=uri),
            review_route="internal:repo-documents",
        )
    gone = store.documents[uri]
    assert out.deleted and gone.superseded_at is not None
    assert _settings_of(gone) == {**_settings_of(gone), **columns}  # a delete keeps them
    return gone


def _built_from(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The `built_from` each document insert names from here on."""
    seen: list[str] = []
    insert_one = documents_repo.insert_one

    async def insert_seeing(row: Any, **kw: Any) -> None:
        seen.append(kw["built_from"])
        await insert_one(row, **kw)

    monkeypatch.setattr(documents_repo, "insert_one", insert_seeing)
    return seen


@pytest.mark.parametrize("setting", list(_SETTINGS))
async def test_a_write_at_a_free_address_takes_the_settings_of_the_document_it_replaces(
    monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """Fails when a write that names the document it replaces under another address
    stores the defaults, another name or time than the stored one, or a setting the
    replaced document does not hold; or when it changes the replaced document."""
    store = _Claimed(monkeypatch)
    former = await _stored(store, FORMER, **_SETTINGS[setting])

    out = await _write(NEW, moved_from=former)

    new = store.documents[NEW]
    assert (out.outcome, out.revision, new.actor) == ("published", 1, leg.ACTOR)
    assert _settings_of(new) == _settings_of(former)
    assert {c: getattr(new, c) for c in _SETTINGS[setting]} == _SETTINGS[setting]
    assert store.documents[FORMER] == former


async def test_a_live_document_at_the_address_keeps_its_own_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write over a live document copies the settings of the document it
    names as replaced: a setting removed at the address would come back, and one set
    there would be lost. Fails too when that insert names the replaced document, not
    the live one, as the document it is built from."""
    store = _Claimed(monkeypatch)
    former = await _stored(store, FORMER, **_EVERY)
    live = await _stored(store, NEW, auto_anchors_off=1)
    built_from = _built_from(monkeypatch)

    out = await _write(NEW, "Drain the queue first.", moved_from=former)

    new = store.documents[NEW]
    assert (out.revision, new.content) == (2, "# Runbook\n\nDrain the queue first.\n")
    assert _settings_of(new) == _settings_of(live) != _settings_of(former)
    assert built_from == [live.doc_id]


@pytest.mark.parametrize("protected", [False, True])
async def test_a_deleted_documents_protection_stays_unless_the_replaced_one_holds_one(
    monkeypatch: pytest.MonkeyPatch, protected: bool
) -> None:
    """Fails when a write over a deleted protected document that names an unprotected
    document as replaced drops the protection kept at the address, when it keeps the
    deleted document's protection over the replaced document's own, when it takes
    another setting from the deleted document, or when its revision starts again."""
    store = _Claimed(monkeypatch)
    theirs = {
        "protected_by": "human:bob@example.com",
        "protected_at": datetime(2025, 6, 7, 8, 9, 10),
        "protected_channel": "http",
    }
    gone = await _deleted(store, NEW, auto_anchors_off=1, **theirs)
    former = await _stored(store, FORMER, check_off=1, **(_PROTECTED if protected else {}))

    out = await _write(NEW, moved_from=former)

    new = store.documents[NEW]
    assert out.revision == gone.revision + 1 and new.superseded_at is None
    assert (new.check_off, new.auto_anchors_off) == (1, 0)
    assert {c: getattr(new, c) for c in theirs} == (_PROTECTED if protected else theirs)


async def test_the_insert_names_the_replaced_document_as_built_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the row that carries the replaced document's columns does not name it
    to the store: under the Postgres authority a commit built from a document an
    erasure removed since it was read would store that document's names again. Fails
    too when a write that names no replaced document names one."""
    store = _Claimed(monkeypatch)
    former = await _stored(store, FORMER, **_PROTECTED)
    built_from = _built_from(monkeypatch)

    await _write(NEW, moved_from=former)
    await _write("repo-doc:5f6a7b8c9d:README.md")
    assert built_from == [former.doc_id, ""]


@pytest.mark.parametrize(
    "wrong",
    [
        {"namespace": "another"},
        {"org": "another"},
        {"superseded_at": _SET_AT},
    ],
    ids=["another_namespace", "another_org", "deleted"],
)
async def test_a_row_that_is_no_live_document_of_the_scope_is_refused(
    monkeypatch: pytest.MonkeyPatch, wrong: dict[str, Any]
) -> None:
    """Fails when a write takes settings from a document of another org or namespace,
    or from a deleted one, or reads, embeds or stores anything before it refuses."""
    store = _Claimed(monkeypatch)
    former = (await _stored(store, FORMER, **_EVERY)).model_copy(update=wrong)
    held = dict(store.documents)
    store.log.clear()
    store.embedder.texts.clear()

    with pytest.raises(ValueError, match="moved_from"):
        await _write(NEW, moved_from=former)
    assert not store.log and not store.embedder.texts and not store.claims.held
    assert store.documents == held
