"""The profile the MCP session primer inlines is a recall read the server makes on its own.

It reads per-item rows as the connection's `?include_per_item=` asks: the caller's own
when the URL names none or `own`, none for `false`, and for `true` every row the caller's
check admits, within the collections' `recall_per_item`. The same holds on the five
surfaces that serve the primer. When the render leaves out sections the caller may read,
the profile ends with one line that counts them and names `profile.render`. When it
inlines the caller's own sections that carry per-item entries, one more line names them,
never an item, and the ways to end what they do to the session's writes. The render is
recorded as the run's reads before the primer serves it, unless it served no section, and
a record that fails leaves the profile out.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.core import per_item_scope, request_work
from server.core.per_item_scope import RECALL_LIMIT, Items, Rows
from server.memory.api.models_profile import ProfileRenderOutput
from server.settings import settings
from server.transport import mcp, mcp_primer
from tests.unit._mcp_request import handle_request
from tests.unit._run_reads_gate import install_gate_key
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal
from tests.unit.test_run_reads_record import SETS, _recorded, recording_store

DEFAULTS = {"org": "o", "namespace": "ns", "agent": "bot"}
CALLER = principal(org="o", namespaces=("ns",), subject="sa:reader")
# A bot that can write: its reads are recorded under its token's run key.
WRITER = principal("writer", org="o", namespaces=("ns",), subject="sa:helper", token_id="jti-w")
SECTION = '<section label="persona">answer in English</section>'
PRIMER = "loom://primer"

# Each surface's request.
SURFACES: dict[str, tuple[str, dict[str, Any]]] = {
    "initialize": ("initialize", {}),
    "server/discover": ("server/discover", {}),
    "the loom prompt": ("prompts/get", {"name": "loom"}),
    "loom://primer": ("resources/read", {"uri": PRIMER}),
    "loom_activate": ("tools/call", {"name": "loom_activate", "arguments": {}}),
}
# What the connection names, and the (items, rows, clamp) the render reads under.
ASKED: dict[str, tuple[per_item_scope.Sent, tuple[Items, Rows, frozenset[str]]]] = {
    "nothing": (None, (Items.NONE, Rows.OWN, frozenset())),
    "own": ("own", (Items.NONE, Rows.OWN, frozenset())),
    "false": (False, (Items.NONE, Rows.NONE, frozenset())),
    "true": (True, (Items.ADMITTED, Rows.ADMITTED, frozenset({RECALL_LIMIT}))),
}


@pytest.fixture
def renders(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[per_item_scope.PerItemScope]]:
    """The caller's defaults, a standard namespace, no mentor warm-up and no ledger row;
    a render that answers one section and keeps the scope it ran under. Nothing is bound
    before or after the test."""
    import server.identity.app.namespace_classification as classification
    from server.insights.app import mentor

    seen: list[per_item_scope.PerItemScope] = []

    async def defaults(*_a: Any, **_k: Any) -> dict[str, Any]:
        return dict(DEFAULTS)

    async def standard(org: str, namespace: str) -> bool:
        return False

    async def render(_inp: Any) -> ProfileRenderOutput:
        seen.append(per_item_scope.current())
        return ProfileRenderOutput(
            rendered=SECTION, section_count=1, total_chars=len(SECTION), labels=["persona"]
        )

    monkeypatch.setattr(mcp_primer, "_caller_defaults", defaults)
    monkeypatch.setattr(mcp_primer, "_emit_mcp_event", lambda **_k: None)
    monkeypatch.setattr(classification, "is_restricted", standard)
    monkeypatch.setattr(mentor, "warm_profile", lambda *_a, **_k: None)
    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", render)
    RecordingCH(strict=False).install(monkeypatch)
    per_item_scope.clear()
    yield seen
    per_item_scope.clear()


@pytest.mark.parametrize("asked", ASKED)
@pytest.mark.parametrize("surface", SURFACES)
async def test_each_surface_reads_the_profile_as_the_connection_asks(
    surface: str, asked: str, renders: list[per_item_scope.PerItemScope]
) -> None:
    """One render per surface, under the recall scope the connection's value resolves
    to, which ends with the render: the rest of the message reads under none."""
    sent, expected = ASKED[asked]
    per_item_scope.bind_connection(sent)
    method, params = SURFACES[surface]
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    with acting_as(CALLER):
        answer = await handle_request(request, auth=CALLER, toolset="core")
    assert SECTION in str(answer)
    (scope,) = renders
    assert (scope.items, scope.rows, scope.clamp) == expected
    assert scope.own_actor and scope.counts
    assert per_item_scope.current() == per_item_scope.UNBOUND


@pytest.mark.parametrize(
    ("raw", "sent"), [("false", False), ("OWN", "own"), ("yes", True), (None, None), ("x", None)]
)
def test_every_message_binds_the_value_its_url_names(raw: str | None, sent: Any) -> None:
    """Read beside the URL's other selectors, for any method: a value the server cannot
    read is a URL that names none."""
    query = {} if raw is None else {"include_per_item": raw}
    request = SimpleNamespace(query_params=query)
    per_item_scope.bind_connection("own")
    assert mcp._bound_connection(request, {"id": 1}, "initialize") is None  # type: ignore[arg-type]
    assert per_item_scope.connection() == sent


def test_each_post_renders_under_the_value_its_own_url_names(
    renders: list[per_item_scope.PerItemScope], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two connections of one caller that name different values, whose messages are sent
    in turn: each render reads as its own URL says, never as the other's."""
    import server.auth.bearer as bearer_mod
    from server.settings import settings

    async def verify(_token: str) -> Any:
        return CALLER

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    monkeypatch.setattr(bearer_mod, "authenticate_token", verify)
    monkeypatch.setattr("server.auth.jwt.authenticate_token", verify)
    app = FastAPI()
    mcp.attach(app)
    client = TestClient(app)
    primer = {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": PRIMER}}
    for asked in ("false", "true", "false"):
        response = client.post(
            f"/mcp?toolset=core&include_per_item={asked}",
            json=primer,
            headers={"Authorization": "Bearer reader"},
        )
        assert response.status_code == 200, response.text
        (served,) = response.json()["result"]["contents"]
        assert SECTION in served["text"]
    assert [(s.items, s.rows, s.requested) for s in renders] == [
        (Items.NONE, Rows.NONE, False),
        (Items.ADMITTED, Rows.ADMITTED, True),
        (Items.NONE, Rows.NONE, False),
    ]


def _render_noting(note: Callable[[], None], *, sections: int = 1) -> Any:
    """A render that counts what it leaves out with `note`, and answers `sections`."""

    async def render(_inp: Any) -> ProfileRenderOutput:
        note()
        text = SECTION if sections else ""
        return ProfileRenderOutput(rendered=text, section_count=sections, total_chars=len(text))

    return render


async def _profile(toolset: str = "core", auth: Any = CALLER) -> str:
    with acting_as(auth):
        return await mcp_primer._profile_section(auth, DEFAULTS, toolset=toolset)


@pytest.mark.parametrize(
    ("left_out", "line"),
    [
        (
            ["a"],
            "1 profile section was left out because it carries per-item content; "
            "`profile.render` (via loom_op) serves it.",
        ),
        (
            ["a", "b", "c"],
            "3 profile sections were left out because they carry per-item content; "
            "`profile.render` (via loom_op) serves them.",
        ),
    ],
)
async def test_the_profile_ends_with_one_line_counting_what_it_left_out(
    left_out: list[str], line: str, renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    render = _render_noting(lambda: per_item_scope.note_left_out(left_out))
    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", render)
    text = await _profile()
    assert SECTION in text
    assert text.endswith(f"Don't re-fetch — it's been delivered.\n\n{line}")


async def test_the_line_names_the_op_as_the_connections_listing_does(
    renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    render = _render_noting(lambda: per_item_scope.note_left_out(["a"]))
    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", render)
    assert (await _profile("all")).endswith("`loom_profile_render` serves it.")


async def test_a_render_that_left_everything_out_answers_the_line_alone(
    renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    render = _render_noting(lambda: per_item_scope.note_left_out(["a", "b"]), sections=0)
    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", render)
    assert await _profile() == (
        "\n\n2 profile sections were left out because they carry per-item content; "
        "`profile.render` (via loom_op) serves them."
    )


async def test_a_failed_count_says_sections_may_have_been_left_out(
    renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def failed() -> None:
        per_item_scope.note_left_out(["a"])
        per_item_scope.note_uncounted()

    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", _render_noting(failed))
    assert (await _profile()).endswith(
        "Profile sections that carry per-item content may have been left out; "
        "`profile.render` (via loom_op) serves every section you can read."
    )


@pytest.mark.parametrize(
    "note",
    [lambda: per_item_scope.note_left_out(), lambda: None],
    ids=["nothing left out", "nothing counted"],
)
async def test_a_render_that_left_nothing_out_adds_no_line(
    note: Callable[[], None], renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", _render_noting(note))
    assert (await _profile()).endswith("Don't re-fetch — it's been delivered.")
    monkeypatch.setattr(
        "server.memory.app.profile.handle_profile_render", _render_noting(note, sections=0)
    )
    assert await _profile() == ""


OWN_LINE = (
    "Your profile section 'persona' carries restricted items: inlining it is a per-item read, "
    "so this session's writes carry those items too, and readers the items' access lists "
    "leave out cannot read those writes. To end that, reconnect with `include_per_item=false` "
    "in the connection URL, or delete the section and reconnect; the writes of a session that "
    "does not inline it stop carrying those items once 8h have passed since it was last "
    "inlined."
)


def _render_owning(labels: list[str], *, left_out: tuple[str, ...] = ()) -> Any:
    """A render that serves the caller's own `labels` with per-item entries and counts
    `left_out`."""

    async def render(_inp: Any) -> ProfileRenderOutput:
        per_item_scope.note_left_out(left_out)
        per_item_scope.note_own_sections(labels)
        return ProfileRenderOutput(
            rendered=SECTION, section_count=1, total_chars=len(SECTION), labels=["persona"]
        )

    return render


async def test_the_profile_names_the_callers_own_sections_after_the_left_out_line(
    renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "server.memory.app.profile.handle_profile_render",
        _render_owning(["persona"], left_out=("a",)),
    )
    text = await _profile()
    assert SECTION in text
    assert text.endswith(
        "Don't re-fetch — it's been delivered.\n\n1 profile section was left out because it "
        "carries per-item content; `profile.render` (via loom_op) serves it.\n\n" + OWN_LINE
    )


async def test_the_own_sections_line_follows_the_profile_alone_when_nothing_was_left_out(
    renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "server.memory.app.profile.handle_profile_render", _render_owning(["persona"])
    )
    assert (await _profile()).endswith(f"it's been delivered.\n\n{OWN_LINE}")


@pytest.mark.parametrize(
    ("labels", "said"),
    [
        (
            ["persona", "it's mine"],
            "Your profile sections 'it\\x27s mine', 'persona' carry restricted items: inlining "
            "them is",
        ),
        (
            ["x" * 3000, "persona"],
            "2 of your profile sections carry restricted items: inlining them is",
        ),
    ],
    ids=["two, one quoted", "a name too long to list"],
)
async def test_the_line_names_each_section_quoted_or_counts_them(
    labels: list[str], said: str, renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("server.memory.app.profile.handle_profile_render", _render_owning(labels))
    line = (await _profile()).rsplit("\n\n", 1)[1]
    assert line.startswith(said)
    assert line.endswith(
        "or delete the sections and reconnect; the writes of a session that does not inline "
        "them stop carrying those items once 8h have passed since they were last inlined."
    )


async def test_one_section_too_long_to_list_is_counted_in_the_singular(
    renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "server.memory.app.profile.handle_profile_render", _render_owning(["x" * 3000])
    )
    line = (await _profile()).rsplit("\n\n", 1)[1]
    assert line.startswith("1 of your profile sections carries restricted items: inlining it is")
    assert "or delete the section and reconnect;" in line


async def test_a_plugin_connection_names_the_plugins_options(
    renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its user does not edit the connection URL: the line names the options its
    SessionStart line names."""
    monkeypatch.setattr(
        "server.memory.app.profile.handle_profile_render", _render_owning(["persona"])
    )
    with acting_as(CALLER):
        text = await mcp_primer._profile_section(
            CALLER, DEFAULTS, toolset="coding", schema_profile="plugin"
        )
    line = text.rsplit("\n\n", 1)[1]
    assert line.startswith("Your profile section 'persona' carries restricted items")
    assert (
        "To end that, set the plugin's `automatic_per_item` option to false and "
        "`include_per_item=false` in its `server_url`, or delete the section, and start a new "
        "session; the writes" in line
    )
    assert "connection URL" not in line


async def test_the_line_names_the_window_a_read_counts_toward_later_writes(
    renders: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A per-item read counts toward the reader's later writes for the configured window,
    so the ways out hold for a session that no longer inlines the section once it passed."""
    monkeypatch.setattr(settings, "labels_token_run_window_s", 5400)
    monkeypatch.setattr(
        "server.memory.app.profile.handle_profile_render", _render_owning(["persona"])
    )
    assert (await _profile()).endswith("once 1h30m have passed since it was last inlined.")


@pytest.fixture
def run_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """The run's record store of `test_run_reads_record`, over the `renders` fixture's
    ClickHouse fake: what the record wrote is read back from it."""
    install_gate_key(monkeypatch)
    yield from recording_store(monkeypatch)


def _render_serving(*label_sets: int) -> Any:
    """A render that serves one section of `ns~derived` under each of `label_sets`."""

    async def render(_inp: Any) -> ProfileRenderOutput:
        for label_set_id in label_sets:
            request_work.note_served_row("ns~derived", label_set_id=label_set_id, reach_removed=[])
        n = len(label_sets)
        text = SECTION if n else ""
        return ProfileRenderOutput(
            rendered=text, section_count=n, total_chars=len(text), labels=["persona"][:n]
        )

    return render


async def test_the_render_is_recorded_as_the_runs_reads_before_the_primer_serves_it(
    renders: list[Any], run_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record holds the namespace and the entries of each label set the render served,
    as a call of profile.render records them; a render that served no section decides
    nothing about a record and records nothing, and a record that fails serves no
    profile."""
    from server.memory.app import run_reads

    SETS["ns~derived"] = ((8, ("p#0",)), (9, ("q#0",)))
    decided: list[str] = []
    recording = run_reads.recording

    async def deciding(op: Any, *args: Any) -> Any:
        decided.append(op.name)
        return await recording(op, *args)

    monkeypatch.setattr(run_reads, "recording", deciding)
    render = "server.memory.app.profile.handle_profile_render"
    monkeypatch.setattr(render, _render_serving())
    assert await _profile(auth=WRITER) == ""
    assert run_store.rows() == [] and decided == []
    monkeypatch.setattr(render, _render_serving(8))
    assert SECTION in await _profile(auth=WRITER)
    assert decided == ["profile.render"]
    assert _recorded(run_store) == [("ns", 0), ("p", 0)]
    assert {r["run_key"] for r in run_store.rows()} == {"tok:jti-w::"}
    run_store.fail_records = True
    monkeypatch.setattr(render, _render_serving(9))
    assert await _profile(auth=WRITER) == ""
