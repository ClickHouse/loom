"""`profile.render` serves the sections that carry per-item content as the request's
per-item scope says.

The statement reads every section the caller's per-item check admits, and the scope's rows
mode decides which of them it serves: under `own` a section whose label set carries items
only when the caller wrote it, under `none` none of them. The sections it leaves out are
counted in the scope's `include_per_item` entry, from the same read. The session primer
renders the profile under the scope the connection's `?include_per_item=` resolves to, so
it inlines a section labelled with another writer's per-item content, and the caller's
own kept one, as the connection asks, and ends with a line counting what it left out.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope, per_item_scope
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.memory.api.models_profile import ProfileRenderInput, ProfileRenderOutput
from server.memory.app.profile import handle_profile_render
from server.memory.app.provenance import writer_actor
from server.transport import mcp_primer
from tests.unit.ch_fake import Answer, RecordingCH
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
CALLER = principal(org=ORG, namespaces=(NS,), subject="sa:reader")
OTHER = "agent:other"
# Set 7 names a namespace alone. Set 8 carries items every one of whose lists admits the
# caller, on a row another writer labelled; set 9 carries them too, on the caller's own row
# kept for them. Set 10 is one a collection limit lets the caller read on their own rows
# alone.
PLAIN, LABELLED, KEPT, OWN_ONLY = 7, 8, 9, 10


def _me() -> str:
    """The caller's writer actor, which their own rows carry."""
    with acting_as(CALLER):
        return writer_actor()


ME = _me()
SCOPE = LabelScope(
    targets=(NS,),
    shadows={SHADOW: (PLAIN, LABELLED, KEPT)},
    per_item={SHADOW: frozenset({LABELLED, KEPT})},
)


def _row(key: str, namespace: str, label_set_id: int, actor: str) -> dict[str, Any]:
    return {
        "memory_key": key,
        "agent": "bot",
        "value": f'"{key} text"',
        "memory_id": f"id-{key}",
        "namespace": namespace,
        "actor": actor,
        "label_set_id": label_set_id,
    }


ROWS = [
    _row("launch", SHADOW, LABELLED, OTHER),
    _row("notes", SHADOW, KEPT, ME),
    _row("persona", NS, 0, OTHER),
    _row("style", SHADOW, PLAIN, OTHER),
]


def _store(
    monkeypatch: pytest.MonkeyPatch, answer: Answer, scope: LabelScope = SCOPE
) -> RecordingCH:
    """A loader that answers `scope` and a store whose profile read answers `answer`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    client = RecordingCH(strict=False).on("memory_type = 'profile'", answer)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    return client


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    return _store(monkeypatch, lambda *_: list(ROWS))


def _counting(rows: Rows) -> PerItemScope:
    return PerItemScope(Items.NONE, rows, own_actor=ME, counts=True)


async def _render(
    scope: PerItemScope, labels: list[str] | None = None
) -> tuple[ProfileRenderOutput, Any]:
    """The render under `scope`, and its `include_per_item` entry."""
    with per_item_scope.bound(scope):
        out = await handle_profile_render(
            ProfileRenderInput(org=ORG, namespace=NS, agent="bot", labels=labels)
        )
        return out, per_item_scope.applied_entry()


@pytest.mark.parametrize(
    ("rows", "labels", "left_out"),
    [
        (Rows.OWN, ["notes", "persona", "style"], 1),
        (Rows.NONE, ["persona", "style"], 2),
        (Rows.ADMITTED, ["launch", "notes", "persona", "style"], 0),
    ],
)
async def test_the_rows_mode_decides_which_sections_that_carry_items_are_served(
    ch: RecordingCH, rows: Rows, labels: list[str], left_out: int
) -> None:
    out, entry = await _render(_counting(rows))
    assert out.labels == labels and out.section_count == len(labels)
    assert entry is not None and entry.left_out == left_out
    assert entry.served == {"items": "none", "rows": rows.value}


async def test_the_statement_reads_every_section_the_check_admits(ch: RecordingCH) -> None:
    """Whatever the mode, so what it leaves out is counted from the same read."""
    await _render(_counting(Rows.NONE))
    (render,) = [s for s in ch.calls if "memory_type = 'profile'" in s.sql]
    assert {LABELLED, KEPT} <= set(render.params["ls_l0"]) and SHADOW in render.params["lk_n"]
    assert "label_set_id" in render.sql.split("FROM", 1)[0]


async def test_a_set_read_on_the_callers_own_rows_alone_is_read_on_theirs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under `true`, a set a collection limit refuses to every row but the reader's is read
    on the rows the caller wrote; under `none` such a row is left out and counted."""
    scope = LabelScope(targets=(NS,), own_only={SHADOW: frozenset({OWN_ONLY})}, own_actor=ME)
    client = _store(monkeypatch, lambda *_: [_row("clamped", SHADOW, OWN_ONLY, ME)], scope)
    out, _entry = await _render(_counting(Rows.ADMITTED))
    (render,) = [s for s in client.calls if "memory_type = 'profile'" in s.sql]
    assert render.params["ls_o"] == ME and out.labels == ["clamped"]
    out, entry = await _render(_counting(Rows.NONE))
    assert out.labels == [] and entry is not None and entry.left_out == 1


async def test_only_the_asked_sections_are_counted(ch: RecordingCH) -> None:
    out, entry = await _render(_counting(Rows.NONE), labels=["launch", "persona"])
    assert out.labels == ["persona"] and entry is not None and entry.left_out == 1
    _out, entry = await _render(_counting(Rows.NONE), labels=["persona"])
    assert entry is not None and entry.left_out == 0


async def test_outside_a_bound_request_no_section_that_carries_items_is_served(
    ch: RecordingCH,
) -> None:
    out, entry = await _render(per_item_scope.UNBOUND)
    assert out.labels == ["persona", "style"] and entry is None


async def test_a_statement_that_fails_names_no_count(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: Any) -> list[dict[str, Any]]:
        raise RuntimeError("the store is down")

    _store(monkeypatch, fail)
    with per_item_scope.bound(_counting(Rows.OWN)):
        with pytest.raises(RuntimeError):
            await handle_profile_render(ProfileRenderInput(org=ORG, namespace=NS, agent="bot"))
        entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out is None


def _section(key: str) -> str:
    return f'<section label="{key}">{key} text</section>'


ONE_LEFT_OUT = (
    "1 profile section was left out because it carries per-item content; "
    "`profile.render` (via loom_op) serves it."
)
TWO_LEFT_OUT = (
    "2 profile sections were left out because they carry per-item content; "
    "`profile.render` (via loom_op) serves them."
)


@pytest.mark.parametrize(
    ("sent", "inlined", "ending"),
    [
        (None, ["notes", "persona", "style"], ONE_LEFT_OUT),
        ("own", ["notes", "persona", "style"], ONE_LEFT_OUT),
        (False, ["persona", "style"], TWO_LEFT_OUT),
        (True, ["launch", "notes", "persona", "style"], "Don't re-fetch — it's been delivered."),
    ],
    ids=["nothing", "own", "false", "true"],
)
async def test_the_primer_inlines_a_labelled_and_a_kept_section_as_the_connection_asks(
    sent: per_item_scope.Sent,
    inlined: list[str],
    ending: str,
    ch: RecordingCH,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another writer's labelled section only at `true`; the caller's own kept section
    unless the connection asks for none; and a line counting what was left out."""
    import server.identity.app.namespace_classification as classification

    async def standard(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(classification, "is_restricted", standard)
    per_item_scope.bind_connection(sent)
    with acting_as(CALLER):
        text = await mcp_primer._profile_section(
            CALLER, {"org": ORG, "namespace": NS, "agent": "bot"}, toolset="core"
        )
    assert [k for k in ("launch", "notes", "persona", "style") if _section(k) in text] == inlined
    assert text.endswith(ending)
