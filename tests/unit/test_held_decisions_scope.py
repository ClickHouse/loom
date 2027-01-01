"""A person's decision on a held value (`loom.knowledge_held_items`) reaches a write's
screen, and a held row a write's text keeps a placeholder of is carried to it, only from a
row the label scope the write decides over the address with admits, on clickhouse-local: a
release, a hold or a purge of the same value at the same address on another label's
document in the derived shadow, or on a target's document that carries a removal the
writer lacks, leaves the write's answer, its stored text, the rows it stores and the
statements it sends as in a world without that row. A write with no scope reads every row.
A row an older build wrote, which carries no label, is no decision in a shadow, and in a
target only for a writer whose scope keeps every row of it, so none while the org's
removals are unread. Past the ids one statement binds, and in a capped shadow, a row's set
is judged by its entries in SQL. A release, a purge, a write taken back and a purge's
carried decisions keep a row's label, and a relabel in place or a move takes the rows that
carry the document's label set and no removal it lacks; a move of a namespace's document
also takes the held rows an older build wrote that its live revision placed, and never
an older build's release or purge, so the copy screens that value by its policy. A
decision that took its version before a relabel landed stays the row's newest version,
also behind the clock, and a purge then leaves no stored version that holds the value;
while a relabelled row's two versions are stored, a reader of the old label alone reads
no decision.

A defect these fail on: a value stored raw, held where the policy refuses or masks, or
masked where it refuses, because a document the writer cannot read decided on it; a
hidden row copied under the writer's label through a placeholder its text holds; a read
that binds every readable set of a shadow, or reads none of a capped one's; a row whose
label a decision, a take-back or a relabel drops or leaves behind; a relabel or a move
that gives the document's label to another document's row at the address, of its set
under a removal it lacks, or to an older build's row it did not place; a move that leaves
a document's own older held values to the source's purge, or copies an older build's
release or purge, which may be another document's; a relabel stored over a decision, or
at the decision's version, which takes back a release or keeps a purged value; and a read
that judges the label of a version older than a row's newest.

The credential-shaped value is joined from parts while a test runs.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.errors import SecretRefusedError
from server.core.label_scope import LabelScope
from server.knowledge.app import held_items as held_app
from server.knowledge.app import move, screening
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


def _unread(**more: Any) -> LabelScope:
    """A writer's scope while the org's removals are unread: every row that carries one is
    left out, and so is a target's row an older build wrote, which carries none to judge."""
    return LabelScope(
        targets=(TARGET,), org=ORG, summary_unread=True, shadows={SHADOW: (READ,)}, **more
    )


class _Sent(KeptCH):
    """The tables on clickhouse-local (the held rows, and the label sets a statement past
    the bound judges a shadow's rows by), and every read sent to them."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, ddl("knowledge_held_items"), ddl("label_sets"))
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
_OLDER_UNREAD = (TARGET, {"carried": False}, _unread())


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
        pytest.param(_OLDER_UNREAD, "released", "redact", id="an-older-builds-row-unread"),
        pytest.param(_OLDER_UNREAD, "held", "refuse", id="an-older-builds-hold-unread"),
        pytest.param(_OLDER_UNREAD, "held", "redact", id="an-older-builds-hold-masked-unread"),
        pytest.param(_OLDER_UNREAD, "purged", "refuse", id="an-older-builds-purge-unread"),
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
    ("namespace", "label", "reader"),
    [
        pytest.param(SHADOW, {"label_set_id": READ}, _scope(), id="the-writers-own-label"),
        pytest.param(TARGET, {}, _scope(unheld=(REMOVAL,)), id="a-target-document-it-reads"),
        pytest.param(TARGET, {"reach_removed": (REMOVAL,)}, _scope(), id="a-removal-it-holds"),
        pytest.param(TARGET, {"carried": False}, _scope(), id="an-older-builds-row-read-whole"),
        pytest.param(TARGET, {}, _unread(), id="a-row-that-carries-its-label-unread"),
        pytest.param(SHADOW, {"label_set_id": READ}, _unread(), id="the-writers-own-label-unread"),
    ],
)
async def test_a_decision_on_a_document_the_writer_reads_applies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    label: dict[str, Any],
    reader: LabelScope,
) -> None:
    """A release keeps the value under a refuse policy, and a hold holds it under a mask
    policy, where the writer reads the version the decision was made on."""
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
    # a scope that leaves no row of the namespace out
    scope = LabelScope(targets=(namespace,), org=ORG)
    return await held_items.listed(ORG, namespace, "", ("", ""), limit=10, scope=scope)


@pytest.mark.parametrize(
    "where",
    [
        pytest.param(_SHADOW_LABEL, id="another-labels-row"),
        pytest.param(_TARGET_REMOVAL, id="a-removed-documents-row"),
        pytest.param(_OLDER_SHADOW, id="an-older-builds-shadow-row"),
        pytest.param(_OLDER_TARGET, id="an-older-builds-row-unread-whole"),
        pytest.param(_OLDER_UNREAD, id="an-older-builds-row-unread"),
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


def _beside(namespace: str, own_set: int) -> list[dict[str, Any]]:
    """At URI in `namespace`: the row of a version of the document of label set `own_set`
    that carries no removal, and three rows of other values beside it, each of which may
    describe another document at the address: one an older build wrote, which carries no
    label; one of another label set; and one of the same set that carries REMOVAL."""

    def another(key: str, state: str, **label: Any) -> dict[str, Any]:
        return {**_row(namespace, state, **label), "match_hmac": f"h-{key}", "item_id": key}

    return [
        _row(namespace, "released", label_set_id=own_set),
        another("older", "held", carried=False),
        another("other", "released", label_set_id=UNREAD),
        another("removed", "released", label_set_id=own_set, reach_removed=(REMOVAL,)),
    ]


# (namespace, the document's label set, whether the document carries REMOVAL)
_DOCUMENTS = [
    pytest.param(SHADOW, READ, False, id="in-a-shadow"),
    pytest.param(TARGET, 0, False, id="in-a-target"),
    pytest.param(SHADOW, READ, True, id="in-a-shadow-under-the-removal"),
    pytest.param(TARGET, 0, True, id="in-a-target-under-the-removal"),
]


def _document(own_set: int, removed: bool) -> Any:
    """The document's row at URI as stored: its label, revision 1 and a text that holds no
    placeholder."""
    removals = [REMOVAL] if removed else []
    return SimpleNamespace(label_set_id=own_set, reach_removed=removals, revision=1, content="")


def _its_rows(removed: bool) -> set[str]:
    """The keys of the rows of `_beside` that describe the document: its own, and the row
    under REMOVAL only when the document carries REMOVAL, so every reader of it reads
    that row too."""
    return {_key(), *(["h-removed"] if removed else [])}


NEW_LABEL = {"label_set_id": 3, "reach_removed": ["fin#1:y"]}


@pytest.mark.parametrize(("namespace", "own_set", "removed"), _DOCUMENTS)
async def test_a_relabel_in_place_moves_the_rows_of_the_document_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, namespace: str, own_set: int, removed: bool
) -> None:
    """The rows that carry the document's label set and no removal it lacks take the new
    label at a later version. Every other row keeps its label and version: a row of
    another set, or one that carries a removal the document lacks, describes another
    document there, and a row an older build wrote carries no label to tell, so the
    document's new readers never follow a decision made on a document they cannot read.
    Fails when a relabel takes the rows by label set alone, or takes an older build's."""
    await _world(tmp_path / "w", monkeypatch, _beside(namespace, own_set))
    await held_items.relabel(ORG, namespace, URI, was=_document(own_set, removed), label=NEW_LABEL)
    relabelled = SimpleNamespace(**NEW_LABEL, revision=1, content="")
    rows = await held_items.rows_of(ORG, namespace, URI, document=relabelled)  # type: ignore[arg-type]
    assert {r["match_hmac"] for r in rows} == _its_rows(removed)
    assert all(_label(r) == (3, ["fin#1:y"], 1) for r in rows)
    for key in sorted({"h-older", "h-other", "h-removed"} - _its_rows(removed)):
        left = await held_items.item(ORG, namespace, "", key.removeprefix("h-"))
        assert left is not None and left["version"] == 5 and left["label_set_id"] != 3


@pytest.mark.parametrize(("namespace", "own_set", "removed"), _DOCUMENTS)
async def test_a_move_copies_the_rows_of_the_document_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, namespace: str, own_set: int, removed: bool
) -> None:
    """The rows a move copies to where the document goes (`rows_of`): those that carry
    its label set and no removal it lacks; never another document's at the address, nor
    one an older build wrote, which stays at the source and goes with its purge. Fails
    when a move takes the rows by label set alone, or takes an older build's."""
    await _world(tmp_path / "w", monkeypatch, _beside(namespace, own_set))
    rows = await held_items.rows_of(ORG, namespace, URI, document=_document(own_set, removed))
    assert {r["match_hmac"] for r in rows} == _its_rows(removed)


def _live(namespace: str, text: str) -> SimpleNamespace:
    """The live row of the document at URI in `namespace` as a move reads it: revision 1,
    holding `text`, of label set READ in the shadow and of no label set in the target."""
    return SimpleNamespace(
        org=ORG,
        namespace=namespace,
        source_uri=URI,
        revision=1,
        content=text,
        label_set_id=READ if namespace == SHADOW else 0,
        reach_removed=[],
    )


@pytest.mark.parametrize("namespace", [TARGET, SHADOW])
async def test_a_move_keeps_the_held_values_an_older_build_placed_in_its_live_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    """A document written before held rows carried a label keeps its own held values
    through a move of a namespace's document: the row an older build wrote that its live
    revision placed (held at that revision, under a placeholder its text holds) is copied
    with the copy's label, and the copy's held list shows it. An older build's row at
    another revision, or one whose placeholder the text does not hold, stays at the
    source, as does every older build's row in a derived shadow, where it may be another
    label's document's. Fails when a move copies none of a namespace document's untied
    rows, so the source's purge deletes values the writer never asked to delete."""
    own = _row(namespace, "held", carried=False)
    elsewhere = {
        **own,
        "match_hmac": "h-rev",
        "item_id": "rev",
        "revision": 2,
        "placeholder_ref": "feedbeef",
    }
    absent = {**own, "match_hmac": "h-absent", "item_id": "absent", "placeholder_ref": "deadbeef"}
    await _world(tmp_path / "w", monkeypatch, [own, elsewhere, absent])
    text = f"rotate {_placeholder(namespace)} and [secret held: cloud_key feedbeef] soon"
    copy = await move._copy_held(_live(namespace, text), {"namespace": "ops", "revision": 3})  # type: ignore[arg-type]
    await copy.insert()
    listed = await held_items.listed(
        ORG, "ops", "", ("", ""), limit=10, scope=LabelScope(targets=("ops",), org=ORG)
    )
    assert [r["match_hmac"] for r in listed] == ([_key()] if namespace == TARGET else [])
    if namespace == TARGET:
        (row,) = copy.rows
        assert (row["revision"], row["sealed_span"], _label(row)) == (3, "sealed", (0, [], 1))


_MASKED = f"deploy with {screen.mask('cloud_key')} now"


async def _copy_has_none(state: str) -> None:
    """The copy at "ops" keeps no row of CLOUD, and the source keeps its row in `state`,
    with no label, for its purge."""
    assert await held_items.item(ORG, "ops", "", held_items.item_id(URI, _key())) is None
    source = await _item()
    assert (source["state"], _label(source)) == (state, (0, [], 0))


@pytest.mark.parametrize(
    ("state", "here", "text", "policy"),
    [
        pytest.param("released", False, TEXT, "hold", id="a-release-held-again"),
        pytest.param("released", False, TEXT, "redact", id="a-release-masked"),
        pytest.param("released", False, TEXT, "refuse", id="a-release-refused"),
        pytest.param("purged", False, _MASKED, "hold", id="a-purge-held"),
        pytest.param("purged", False, _MASKED, "refuse", id="a-purge-refused"),
        pytest.param("released", True, TEXT, "hold", id="a-release-here-held-again"),
        pytest.param("released", True, TEXT, "redact", id="a-release-here-masked"),
        pytest.param("released", True, TEXT, "refuse", id="a-release-here-refused"),
    ],
)
async def test_a_move_leaves_a_decision_on_an_older_builds_row_and_the_copy_screens_by_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    here: bool,
    text: str,
    policy: str,
) -> None:
    """A release or a purge of a row an older build wrote, whichever build stored it, is
    not copied by a move of a namespace's document. A decision on this build (`here`)
    stores the row as read, so the row stays untied, and nothing ties a decided untied row
    to the document: a purge's carry stores every decided row at the address at its floor,
    the live revision, with its reference kept, whatever document it was decided on. The
    copy keeps no row of the value, the source keeps the row for its purge, and the copy's
    next write of the value, even one that reads every row, is screened by the policy
    alone: held, masked or refused where a person had released it, and held or refused
    where a purge had it masked (fail closed). Fails when a move copies an untied decided
    row, which could be another document's decision."""
    await _world(
        tmp_path / "w", monkeypatch, [_row(TARGET, "held" if here else state, carried=False)]
    )
    if here:
        row = held_app._stored(await _item())
        await held_items.insert_held([held_items.decided(row, state, at=datetime(2026, 1, 5))])  # type: ignore[arg-type]
    copy = await move._copy_held(_live(TARGET, text), {"namespace": "ops", "revision": 3})  # type: ignore[arg-type]
    await copy.insert()
    assert list(copy.rows) == []
    await _copy_has_none(state)
    answer = await _answer("ops", policy, [(URI, TEXT)], None)
    held = [(TEXT.replace(CLOUD, _placeholder("ops")), [_key()])]
    expected = {"hold": held, "redact": [(_MASKED, [])]}
    assert answer[0] == "refused" if policy == "refuse" else answer == expected[policy]


async def test_a_move_leaves_an_untied_decided_row_whose_placeholder_its_text_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An untied released row can stand at the document's live revision under a
    placeholder its text holds: a purge's carry stores another document's decided row
    there with its reference kept, and a release interrupted between its decision and its
    rewrite leaves its own row so. Its state alone tells it from a held value the live
    revision placed (`_PLACED_UNTIED`): a move leaves it at the source, and its
    placeholder in the copy is text. That is the cost of the rule: an interrupted release
    of the document's own value, moved, loses the released value to the source's purge.
    Fails when a move takes an untied row by its revision and reference alone."""
    await _world(tmp_path / "w", monkeypatch, [_row(TARGET, "released", carried=False)])
    text = TEXT.replace(CLOUD, _placeholder(TARGET))
    copy = await move._copy_held(_live(TARGET, text), {"namespace": "ops", "revision": 3})  # type: ignore[arg-type]
    await copy.insert()
    assert list(copy.rows) == []
    await _copy_has_none("released")


# A version past ClickHouse's clock: a row a host whose clock ran ahead stored.
AHEAD = 9_000_000_000_000_000_000


async def _versions(ch: _Sent) -> list[tuple[str, str, int]]:
    """Every stored version of CLOUD's row at URI in the target, merged or not (no
    FINAL): its state, sealed value and label set."""
    rows = await ch.query_all(
        f"SELECT state, sealed_span, label_set_id FROM {held_items.TABLE} "
        "WHERE namespace = {ns:String} AND source_uri = {uri:String} ORDER BY version",
        {"ns": TARGET, "uri": URI},
    )
    return [(r["state"], r["sealed_span"], int(r["label_set_id"])) for r in rows]


@pytest.mark.parametrize("version", [5, AHEAD], ids=["clock-past-the-row", "clock-behind-the-row"])
@pytest.mark.parametrize(
    ("state", "changed", "sealed"),
    [("released", {}, "sealed"), ("purged", {"sealed_span": "", "preview": ""}, "")],
)
async def test_a_decision_that_took_its_version_before_a_relabel_stays_the_rows_newest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    changed: dict[str, Any],
    sealed: str,
    version: int,
) -> None:
    """A relabel in place of the document lands between a release's or a purge's read of
    the row and its decision: after the decision took its version (`next_version`), and
    with its insert stored again after the decision's, as when its read runs before the
    decision and its insert commits after. The decision is still the row's newest
    version, also where the row is the namespace's newest and ClickHouse's clock reads
    behind it: a release reads `released`, and a purge keeps no sealed value, on the old
    label, whose readers alone follow it. The purge's delete of the versions older than
    its decision then leaves no stored version that holds the value. Fails when the
    relabel stores its rows past every version the decision could take, or when the
    decision takes `next_version` itself, which a relabelled row equals behind the clock
    and then outranks as the later insert: the released row reads `held` again, and the
    purged one keeps its sealed value in a version the delete does not reach."""
    ch = await _world(tmp_path / "w", monkeypatch, [{**_row(TARGET, "held"), "version": version}])
    row = await _item()
    taken = held_items.next_version  # type: ignore[attr-defined]

    async def relabelled_after(client: Any, table: str, key: dict[str, str]) -> int:
        took = await taken(client, table, key)
        await held_items.relabel(ORG, TARGET, URI, was={}, label=NEW_LABEL)
        return took

    monkeypatch.setattr(held_items, "next_version", relabelled_after)
    decided = held_items.decided(held_app._stored(row), state, at=datetime(2026, 1, 5), **changed)  # type: ignore[arg-type]
    decision = await held_items.insert_held([decided])
    await ch.execute(
        f"INSERT INTO {held_items.TABLE} SELECT * FROM {held_items.TABLE} "
        "WHERE label_set_id = {moved:UInt64}",
        {"moved": NEW_LABEL["label_set_id"]},
    )
    final = await _item()
    assert (final["state"], final["sealed_span"], _label(final)) == (state, sealed, (0, [], 1))
    if state == "purged":
        await held_items.drop_superseded(ORG, TARGET, URI, _key(), decision)
        assert await _versions(ch) == [("purged", "", 0)]


@pytest.mark.parametrize(
    ("namespace", "was", "label", "reader"),
    [
        pytest.param(SHADOW, (READ, ()), (UNREAD, ()), _scope(), id="in-a-shadow"),
        pytest.param(TARGET, (0, ()), (0, (REMOVAL,)), _scope(unheld=(REMOVAL,)), id="in-a-target"),
    ],
)
async def test_after_a_relabel_a_reader_of_the_old_label_alone_reads_no_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    was: tuple[int, tuple[str, ...]],
    label: tuple[int, tuple[str, ...]],
    reader: LabelScope,
) -> None:
    """A relabel in place stores the document's rows again at a later version, and the
    old version stays stored until a merge. A writer who reads the old label and not the
    new one reads no decision on the value while both versions are stored: a read takes
    each row's newest version (FINAL) before it judges the label, so the old version,
    which that writer could read, is never served. Fails when a read judges the label of
    every stored version."""
    old: dict[str, Any] = {"label_set_id": was[0], "reach_removed": was[1]}
    ch = await _world(tmp_path / "w", monkeypatch, [_row(namespace, "released", **old)])
    ch.create(
        f"ALTER TABLE {held_items.TABLE} MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"
    )
    new = {"label_set_id": label[0], "reach_removed": list(label[1])}
    await held_items.relabel(ORG, namespace, URI, was=_document(was[0], bool(was[1])), label=new)
    stored = await ch.query_all(f"SELECT version FROM {held_items.TABLE}")
    assert len(stored) == 2
    ((content, held),) = await _answer(namespace, "redact", [(URI, TEXT)], reader)
    assert CLOUD not in content and screen.mask("cloud_key") in content and held == []


ENTRY, OTHER_ENTRY = "eng#1", "ops#2"


def _judged_in_sql(*, capped: bool) -> LabelScope:
    """A writer of the target whose shadow's sets a statement judges by their entries
    (`label_scope._shadow_term`): a capped shadow, whose sets the loader did not all read,
    or more readable sets than one statement binds, READ among them. It holds ENTRY."""
    admit = label_scope.AdmitContext(frozenset({ENTRY}))
    if capped:
        return LabelScope(targets=(TARGET,), org=ORG, capped=frozenset({SHADOW}), admit=admit)
    ids = (READ, *range(100, 100 + label_scope.SHADOW_IDS_BOUND_MAX))
    return LabelScope(targets=(TARGET,), org=ORG, shadows={SHADOW: ids}, admit=admit)


async def _judged_world(path: Path, monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> _Sent:
    """`row` stored, and the shadow's label sets: READ of ENTRY, UNREAD of OTHER_ENTRY."""
    ch = await _world(path, monkeypatch, [row])
    sets = [(READ, [ENTRY]), (UNREAD, [OTHER_ENTRY])]
    await ch.insert(
        "loom.label_sets",
        [
            {"org": ORG, "namespace": SHADOW, "label_set_id": s, "input_namespaces": entries}
            for s, entries in sets
        ],
    )
    return ch


_REFUSED = ("refused", ["cloud_key"])


@pytest.mark.parametrize("capped", [False, True], ids=["past-the-bound", "a-capped-shadow"])
async def test_a_shadow_judged_in_sql_reads_the_writers_own_rows_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capped: bool
) -> None:
    """Past the ids one statement binds, and in a capped shadow, the screen and the carry
    judge a row's set by its entries as `namespaces_sql` does: a release and a held row of
    the writer's label apply, another label's change nothing, and no statement binds more
    ids than the bound. Fails when the read binds every readable set, or reads no set of a
    capped shadow, whose head the writer is served by its entries (`label_scope.admits`)
    while its decisions and held rows are dropped."""
    reader = _judged_in_sql(capped=capped)
    worlds: list[_Sent] = []
    released = _row(SHADOW, "released", label_set_id=READ)
    worlds.append(await _judged_world(tmp_path / "own", monkeypatch, released))
    assert await _answer(SHADOW, "refuse", [(URI, TEXT)], reader) == [(TEXT, [])]
    another = _row(SHADOW, "released", label_set_id=UNREAD)
    worlds.append(await _judged_world(tmp_path / "other", monkeypatch, another))
    assert await _answer(SHADOW, "refuse", [(URI, TEXT)], reader) == _REFUSED
    held = _row(SHADOW, "held", label_set_id=READ)
    worlds.append(await _judged_world(tmp_path / "kept", monkeypatch, held))
    (row,) = await _kept(SHADOW, reader)
    assert (row["revision"], row["sealed_span"], row["label_set_id"]) == (2, "sealed", READ)
    hidden = _row(SHADOW, "held", label_set_id=UNREAD)
    worlds.append(await _judged_world(tmp_path / "hidden", monkeypatch, hidden))
    assert await _kept(SHADOW, reader) == []
    sent = [params for w in worlds for _, params in w.sent]
    assert sent and all(
        len(v) <= label_scope.SHADOW_IDS_BOUND_MAX
        for params in sent
        for v in params.values()
        if isinstance(v, list)
    )
