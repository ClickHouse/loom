"""A person's decision on a held value (`loom.knowledge_held_items`) reaches a write's
screen only from a row the writer's label scope admits, on clickhouse-local: a release, a
hold or a purge of the same value at the same address on another label's document in the
derived shadow, or on a target's document that carries a removal the writer lacks, leaves
the write's answer, its stored text and the statements its screen sends as in a world
without that row. A row an older build wrote, which carries no label, is no decision in a
shadow, and in a target only for a writer whose scope keeps every row of it.

A defect these fail on: a value stored raw, held where the policy refuses or masks, or
masked where it refuses, because a document the writer cannot read decided on it.

The credential-shaped value is joined from parts while a test runs.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.errors import SecretRefusedError
from server.core.label_scope import LabelScope
from server.knowledge.app import screening
from server.knowledge.domain import screen
from server.knowledge.store import held_items
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, TARGET = "acme", "eng"
SHADOW = naming.shadow_of(TARGET)
URI, OTHER_URI = "kb://eng/runbook.md", "kb://eng/notes.md"
CLOUD = "AKIA" + "Q7" * 8
KEY = b"k" * 32
TEXT = f"deploy with {CLOUD} now"
# The label set the writer reads in the shadow, and another one it does not.
READ, UNREAD = 8, 7
REMOVAL = "ops#5:public"


def _row(
    namespace: str,
    state: str,
    *,
    label_set_id: int = 0,
    reach_removed: tuple[str, ...] = (),
    carried: bool = True,
    uri: str = URI,
) -> dict[str, Any]:
    """The stored row of CLOUD at `uri` in `namespace`, every column but `version`, with
    the label of the document version it describes (none when not `carried`)."""
    key = screen.span_key(KEY, CLOUD)
    return {
        "org": ORG,
        "namespace": namespace,
        "source_uri": uri,
        "match_hmac": key,
        "item_id": held_items.item_id(uri, key),
        "placeholder_ref": screen.ref(key, screen.document_key(ORG, namespace, uri)),
        "kind": "cloud_key",
        "source_name": "",
        "revision": 1,
        "chunk_idx": 0,
        "char_starts": [12],
        "preview": "",
        "sealed_span": "" if state == "purged" else "sealed",
        "state": state,
        "held_at": datetime(2026, 1, 2),
        "decided_by": "",
        "decided_at": None if state == "held" else datetime(2026, 1, 3),
        "removed": 0,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": "user:other",
        "source_class": "asserted",
        "label_set_id": label_set_id,
        "reach_removed": list(reach_removed),
        "label_carried": int(carried),
        "version": 5,
    }


def _scope(*, unheld: tuple[str, ...] = ()) -> LabelScope:
    """A writer of the target that reads the shadow's set READ, and lacks `unheld`."""
    return LabelScope(
        targets=(TARGET,),
        org=ORG,
        unheld={TARGET: unheld} if unheld else {},
        shadows={SHADOW: (READ,)},
    )


class _Sent(KeptCH):
    """The table on clickhouse-local, and every read sent to it."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, ddl("knowledge_held_items"))
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return await super().query_all(sql, params, **kw)


async def _world(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, Any]],
    reader: LabelScope,
) -> _Sent:
    """A store holding `rows`, read by a writer of `reader`'s scope; every replica screens
    and the hold key is KEY."""
    ch = _Sent(path)
    if rows:
        await ch.insert(held_items.TABLE, rows)

    async def opened() -> bool:
        return True

    async def key() -> bytes:
        return KEY

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return reader

    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "_default_client", lambda: ch)
    monkeypatch.setattr(label_scope, "_loader", load)
    return ch


async def _answer(namespace: str, policy: str, texts: list[tuple[str, str]]) -> Any:
    """What a write of `texts` ((source_uri, content) pairs) into `namespace` answers: the
    refused kinds, or each stored text with the keys of the values it holds."""
    try:
        screens = await screening.screen_texts(
            ORG,
            namespace,
            [(uri, text, "", "") for uri, text in texts],
            screening.ScreenPolicy(policy),  # type: ignore[arg-type]
        )
    except SecretRefusedError as e:
        return ("refused", e.extra["kinds"])
    return [(s.content, [h.match_hmac for h in s.held]) for s in screens]


# (namespace the write lands in, the hidden row's namespace and label, the writer's scope)
_SHADOW_LABEL = (SHADOW, {"label_set_id": UNREAD}, _scope())
_TARGET_REMOVAL = (TARGET, {"reach_removed": (REMOVAL,)}, _scope(unheld=(REMOVAL,)))
_OLDER_SHADOW = (SHADOW, {"carried": False}, _scope())
_OLDER_TARGET = (TARGET, {"carried": False}, _scope(unheld=(REMOVAL,)))


@pytest.mark.parametrize(
    ("where", "state", "policy"),
    [
        pytest.param(_SHADOW_LABEL, "released", "redact", id="another-labels-release"),
        pytest.param(_SHADOW_LABEL, "held", "refuse", id="another-labels-hold-refused"),
        pytest.param(_SHADOW_LABEL, "held", "redact", id="another-labels-hold-masked"),
        pytest.param(_SHADOW_LABEL, "purged", "refuse", id="another-labels-purge"),
        pytest.param(_TARGET_REMOVAL, "released", "redact", id="a-removed-documents-release"),
        pytest.param(_TARGET_REMOVAL, "held", "refuse", id="a-removed-documents-hold"),
        pytest.param(_TARGET_REMOVAL, "held", "redact", id="a-removed-documents-hold-masked"),
        pytest.param(_OLDER_SHADOW, "released", "redact", id="an-older-builds-shadow-row"),
        pytest.param(_OLDER_TARGET, "released", "redact", id="an-older-builds-row-unread-whole"),
        pytest.param(_OLDER_TARGET, "held", "refuse", id="an-older-builds-hold-unread-whole"),
    ],
)
async def test_a_decision_on_a_document_the_writer_cannot_read_changes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: tuple[str, dict[str, Any], LabelScope],
    state: str,
    policy: str,
) -> None:
    """The write answers, stores and sends what it would with no such row: the policy
    alone decides the value."""
    namespace, label, reader = where
    texts = [(URI, TEXT)]
    await _world(tmp_path / "without", monkeypatch, [], reader)
    without = await _answer(namespace, policy, texts)
    without_sent = held_items._default_client().sent  # type: ignore[attr-defined]
    hidden = _row(namespace, state, **label)
    await _world(tmp_path / "with", monkeypatch, [hidden], reader)
    assert await _answer(namespace, policy, texts) == without
    assert held_items._default_client().sent == without_sent  # type: ignore[attr-defined]
    if policy == "refuse":
        assert without[0] == "refused"
    else:
        ((content, held),) = without
        assert CLOUD not in content and screen.mask("cloud_key") in content and held == []


@pytest.mark.parametrize(
    ("namespace", "label", "unheld"),
    [
        pytest.param(SHADOW, {"label_set_id": READ}, (), id="the-writers-own-label"),
        pytest.param(TARGET, {}, (REMOVAL,), id="a-target-document-it-reads"),
        pytest.param(TARGET, {"reach_removed": (REMOVAL,)}, (), id="a-removal-it-holds"),
        pytest.param(TARGET, {"carried": False}, (), id="an-older-builds-row-read-whole"),
    ],
)
async def test_a_decision_on_a_document_the_writer_reads_applies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    label: dict[str, Any],
    unheld: tuple[str, ...],
) -> None:
    """A release keeps the value under a refuse policy, and a hold holds it under a mask
    policy, where the writer reads the version the decision was made on."""
    reader = _scope(unheld=unheld)
    await _world(tmp_path / "released", monkeypatch, [_row(namespace, "released", **label)], reader)
    assert await _answer(namespace, "refuse", [(URI, TEXT)]) == [(TEXT, [])]
    await _world(tmp_path / "held", monkeypatch, [_row(namespace, "held", **label)], reader)
    ((content, held),) = await _answer(namespace, "redact", [(URI, TEXT)])
    assert CLOUD not in content and held == [screen.span_key(KEY, CLOUD)]


async def test_one_read_takes_each_documents_own_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bulk write of two documents reads their decisions in one statement: the release
    the writer reads keeps its value, the other label's release beside it changes
    nothing."""
    rows = [
        _row(SHADOW, "released", label_set_id=READ),
        _row(SHADOW, "released", label_set_id=UNREAD, uri=OTHER_URI),
    ]
    ch = await _world(tmp_path / "w", monkeypatch, rows, _scope())
    answer = await _answer(SHADOW, "redact", [(URI, TEXT), (OTHER_URI, TEXT)])
    assert answer[0] == (TEXT, [])
    assert CLOUD not in answer[1][0] and screen.mask("cloud_key") in answer[1][0]
    assert len(ch.sent) == 1
