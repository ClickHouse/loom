"""A person's decision on a held value (`loom.knowledge_held_items`) reaches a write's
screen, and a held row a write's text keeps a placeholder of is carried to it, only from a
row the label scope the write decides over the address with admits, on clickhouse-local: a
release, a hold or a purge of the same value at the same address on another label's
document in the derived shadow, or on a target's document that carries a removal the
writer lacks, leaves the write's answer, its stored text, the rows it stores and the
statements it sends as in a world without that row. A write with no scope reads every row.
A row an older build wrote, which carries no label, is no decision in a shadow, and in a
target only for a writer whose scope keeps every row of it; while the org's removals are
unread, a write that would decide on its value refuses. A release, a purge, a write taken
back and a purge's carried decisions keep a row's label, and a relabel in place moves the
rows of the document's label set to its new one.

A defect these fail on: a value stored raw, held where the policy refuses or masks, or
masked where it refuses, because a document the writer cannot read decided on it; a
hidden row copied under the writer's label through a placeholder its text holds; a
person's decision on an older build's row stored over while it cannot be judged; and a
row whose label a decision, a take-back or a relabel drops or leaves behind.

The credential-shaped value is joined from parts while a test runs.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import naming
from server.core.errors import SecretRefusedError
from server.core.label_scope import LabelScope
from server.knowledge.app import held_items as held_app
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


async def _world(path: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> _Sent:
    """A store holding `rows`; every replica screens and the hold key is KEY."""
    ch = _Sent(path)
    if rows:
        await ch.insert(held_items.TABLE, rows)

    async def opened() -> bool:
        return True

    async def key() -> bytes:
        return KEY

    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "_default_client", lambda: ch)
    return ch


async def _answer(
    namespace: str, policy: str, texts: list[tuple[str, str]], scope: LabelScope | None
) -> Any:
    """What a write of `texts` ((source_uri, content) pairs) into `namespace` that decides
    over the documents at their addresses under `scope` answers: the refused kinds, or
    each stored text with the keys of the values it holds."""
    try:
        screens = await screening.screen_texts(
            ORG,
            namespace,
            [(uri, text, "", "") for uri, text in texts],
            screening.ScreenPolicy(policy),  # type: ignore[arg-type]
            scope,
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
    await _world(tmp_path / "without", monkeypatch, [])
    without = await _answer(namespace, policy, texts, reader)
    without_sent = held_items._default_client().sent  # type: ignore[attr-defined]
    hidden = _row(namespace, state, **label)
    await _world(tmp_path / "with", monkeypatch, [hidden])
    assert await _answer(namespace, policy, texts, reader) == without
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
    await _world(tmp_path / "released", monkeypatch, [_row(namespace, "released", **label)])
    assert await _answer(namespace, "refuse", [(URI, TEXT)], reader) == [(TEXT, [])]
    await _world(tmp_path / "held", monkeypatch, [_row(namespace, "held", **label)])
    ((content, held),) = await _answer(namespace, "redact", [(URI, TEXT)], reader)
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
    ch = await _world(tmp_path / "w", monkeypatch, rows)
    answer = await _answer(SHADOW, "redact", [(URI, TEXT), (OTHER_URI, TEXT)], _scope())
    assert answer[0] == (TEXT, [])
    assert CLOUD not in answer[1][0] and screen.mask("cloud_key") in answer[1][0]
    assert len(ch.sent) == 1


async def test_a_write_with_no_scope_reads_every_rows_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that decides over the document at the address as read (a sync, a job, an
    internal rewrite) follows the decision on that document whatever its label."""
    await _world(tmp_path / "w", monkeypatch, [_row(SHADOW, "released", label_set_id=UNREAD)])
    assert await _answer(SHADOW, "refuse", [(URI, TEXT)], None) == [(TEXT, [])]


def _unread(**more: Any) -> LabelScope:
    """A writer's scope while the org's removals are unread: every row that carries one is
    left out, and an older build's row can be neither admitted nor left out."""
    return LabelScope(
        targets=(TARGET,), org=ORG, summary_unread=True, shadows={SHADOW: (READ,)}, **more
    )


@pytest.mark.parametrize("state", ["released", "held", "purged"])
@pytest.mark.parametrize("policy", ["redact", "hold", "refuse"])
async def test_a_write_over_an_older_builds_row_it_cannot_judge_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, policy: str
) -> None:
    """While the removals are unread, a target's row that carries no label may be one
    the writer reads or one it does not: the write of its value refuses, retryable, and
    stores nothing over the decision, whatever the policy and the decision."""
    await _world(tmp_path / "w", monkeypatch, [_row(TARGET, state, carried=False)])
    with pytest.raises(LabelStateUnavailable) as e:
        await _answer(TARGET, policy, [(URI, TEXT)], _unread())
    assert (e.value.status_code, e.value.extra["reason"]) == (503, "label_state_unavailable")


_REFUSED = ("refused", ["cloud_key"])


@pytest.mark.parametrize(
    ("row", "scope", "answer"),
    [
        pytest.param(
            {"uri": OTHER_URI, "carried": False}, _unread(), _REFUSED, id="at-another-address"
        ),
        pytest.param({"carried": False}, _scope(unheld=(REMOVAL,)), _REFUSED, id="removals-read"),
        pytest.param({}, _unread(), [(TEXT, [])], id="a-row-that-carries-its-label"),
    ],
)
async def test_a_write_refuses_only_over_a_value_whose_row_it_cannot_judge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    row: dict[str, Any],
    scope: LabelScope,
    answer: Any,
) -> None:
    """An older build's row of another address, one while the removals are read, and a
    row that carries its label refuse nothing: the write answers as with no row, or
    follows the decision it reads. So does an older build's row of another value at the
    address."""
    await _world(tmp_path / "w", monkeypatch, [_row(TARGET, "released", **row)])
    assert await _answer(TARGET, "refuse", [(URI, TEXT)], scope) == answer
    other = {**_row(TARGET, "released", carried=False), "match_hmac": screen.span_key(KEY, "x")}
    await _world(tmp_path / "other", monkeypatch, [other])
    assert await _answer(TARGET, "refuse", [(URI, TEXT)], _unread()) == _REFUSED


def _placeholder(namespace: str) -> str:
    """The placeholder CLOUD left when held in the document at URI in `namespace`."""
    ref = screen.ref(screen.span_key(KEY, CLOUD), screen.document_key(ORG, namespace, URI))
    return f"[secret held: cloud_key {ref}]"


async def _kept(namespace: str, scope: LabelScope | None) -> list[dict[str, Any]]:
    """The held rows a write of a text that keeps CLOUD's placeholder into `namespace`
    stores, labelled as a version of label set READ, deciding under `scope`; the rows are
    inserted, as the write inserts them before its row."""
    text = f"rotate {_placeholder(namespace)} soon"
    (s,) = await screening.screen_texts(ORG, namespace, [(URI, text, "", "")], None, scope)
    rows = await screening.held_rows(
        s,
        org=ORG,
        namespace=namespace,
        source_uri=URI,
        revision=2,
        chunk_of=lambda _: 0,
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "asserted"},
        actor="user:writer",
        at=datetime(2026, 1, 4),
        label=held_items.label_of({"label_set_id": READ if namespace == SHADOW else 0}),
        scope=scope,
    )
    await held_items.insert_held(rows)
    return rows


async def _listed(namespace: str) -> list[dict[str, Any]]:
    """The held list of the address's source: every held row of `namespace` stored."""
    return await held_items.listed(ORG, namespace, "", ("", ""), limit=10)


@pytest.mark.parametrize(
    "where",
    [
        pytest.param(_SHADOW_LABEL, id="another-labels-row"),
        pytest.param(_TARGET_REMOVAL, id="a-removed-documents-row"),
        pytest.param(_OLDER_SHADOW, id="an-older-builds-shadow-row"),
        pytest.param(_OLDER_TARGET, id="an-older-builds-row-unread-whole"),
    ],
)
async def test_a_placeholder_of_a_row_the_writer_cannot_read_carries_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: tuple[str, dict[str, Any], LabelScope]
) -> None:
    """A text that holds the placeholder of a held row of a document the writer cannot
    read stores the rows, sends the statements and leaves the held list a text holding a
    placeholder no row names does: the row is never copied under the writer's label, and
    a later release never writes its value into the writer's text."""
    namespace, label, reader = where
    await _world(tmp_path / "without", monkeypatch, [])
    without = await _kept(namespace, reader)
    without_sent = list(held_items._default_client().sent)  # type: ignore[attr-defined]
    assert without == [] and await _listed(namespace) == []
    await _world(tmp_path / "with", monkeypatch, [_row(namespace, "held", **label)])
    listed = await _listed(namespace)
    held_items._default_client().sent.clear()  # type: ignore[attr-defined]
    assert await _kept(namespace, reader) == without
    assert held_items._default_client().sent == without_sent  # type: ignore[attr-defined]
    assert await _listed(namespace) == listed


@pytest.mark.parametrize(
    ("namespace", "label", "scope"),
    [
        pytest.param(SHADOW, {"label_set_id": READ}, _scope(), id="the-writers-own-label"),
        pytest.param(SHADOW, {"label_set_id": UNREAD}, None, id="a-rewrite-with-no-caller"),
    ],
)
async def test_a_placeholder_of_a_row_the_write_reads_carries_it_under_the_new_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    label: dict[str, Any],
    scope: LabelScope | None,
) -> None:
    """The row of a value an earlier write held, which the writer reads (or every row, for
    a rewrite with no caller), is placed again at the new revision with its value and the
    new version's label."""
    await _world(tmp_path / "w", monkeypatch, [_row(namespace, "held", **label)])
    (row,) = await _kept(namespace, scope)
    assert (row["revision"], row["sealed_span"], row["label_set_id"]) == (2, "sealed", READ)


async def _item(namespace: str = TARGET) -> dict[str, Any]:
    """CLOUD's row at URI as the held op reads it, every column."""
    found = await held_items.item(ORG, namespace, "", held_items.item_id(URI, _key()))
    assert found is not None
    return found


def _key() -> str:
    return screen.span_key(KEY, CLOUD)


def _label(row: dict[str, Any]) -> tuple[int, list[str], int]:
    return (row["label_set_id"], row["reach_removed"], row["label_carried"])


LABELLED: dict[str, Any] = {"label_set_id": READ, "reach_removed": (REMOVAL,)}


@pytest.mark.parametrize(
    ("state", "changed"),
    [("released", {}), ("purged", {"sealed_span": "", "preview": ""})],
)
async def test_a_person_s_decision_keeps_the_rows_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, changed: dict[str, Any]
) -> None:
    """A release or a purge, as the held op stores it, keeps the label of the version the
    row describes: its readers alone follow the decision."""
    await _world(tmp_path / "w", monkeypatch, [_row(TARGET, "held", **LABELLED)])
    row = await _item()
    await held_items.insert_held(
        [held_items.decided(held_app._stored(row), state, at=datetime(2026, 1, 5), **changed)]  # type: ignore[arg-type]
    )
    decided = await _item()
    assert decided["state"] == state and _label(decided) == (READ, [REMOVAL], 1)


async def test_a_write_taken_back_puts_back_the_rows_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write whose row did not land puts back the row it replaced, label included."""
    await _world(tmp_path / "w", monkeypatch, [_row(TARGET, "released", **LABELLED)])
    replaced = await held_items.stored_rows(ORG, TARGET, [(URI, _key())])
    written = {**held_app._stored(await _item()), "state": "held", "revision": 2}
    written.update(held_items.label_of({}))
    await held_items.insert_held([written])
    assert _label(await _item()) == (0, [], 1)
    await held_items.restore([written], replaced)
    back = await _item()
    assert (back["state"], back["revision"], _label(back)) == ("released", 1, (READ, [REMOVAL], 1))


async def test_a_purges_carried_decision_keeps_the_rows_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision a purge of the versions below carries to its floor keeps its label."""
    await _world(tmp_path / "w", monkeypatch, [_row(TARGET, "released", **LABELLED)])
    await held_items.carry_decisions(ORG, TARGET, {URI: 4})
    carried = await _item()
    assert (carried["revision"], carried["state"]) == (4, "released")
    assert _label(carried) == (READ, [REMOVAL], 1)


async def test_a_relabel_in_place_moves_the_rows_of_the_documents_label_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rows of the document's label set, and an older build's row, take the new
    label at a later version; a row of another label set at the address describes another
    document's version and keeps its own."""
    own = _row(SHADOW, "released", label_set_id=READ)
    older = {**_row(SHADOW, "held", carried=False), "match_hmac": "h-older", "item_id": "older"}
    other = {**_row(SHADOW, "released", label_set_id=UNREAD), "match_hmac": "h-other"}
    other["item_id"] = "other"
    await _world(tmp_path / "w", monkeypatch, [own, older, other])
    await held_items.relabel(
        ORG, SHADOW, URI, was=READ, label={"label_set_id": 3, "reach_removed": [REMOVAL]}
    )
    rows = await held_items.rows_of(ORG, SHADOW, URI, label_set_id=3)
    assert {r["match_hmac"]: _label(r) for r in rows} == {
        _key(): (3, [REMOVAL], 1),
        "h-older": (3, [REMOVAL], 1),
    }
    (left,) = await held_items.rows_of(ORG, SHADOW, URI, label_set_id=UNREAD)
    assert (left["match_hmac"], _label(left)) == ("h-other", (UNREAD, [], 1))
