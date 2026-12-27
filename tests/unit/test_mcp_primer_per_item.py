"""The profile the MCP session primer inlines is a recall read the server makes on its own.

It reads per-item rows as the connection's `?include_per_item=` asks: the caller's own
when the URL names none or `own`, none for `false`, and for `true` every row the caller's
check admits, within the collections' `recall_per_item`. The same holds on the five
surfaces that serve the primer. When the render leaves out sections the caller may read,
the profile ends with one line that counts them and names `profile.render`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.core import per_item_scope
from server.core.per_item_scope import RECALL_LIMIT, Items, Rows
from server.memory.api.models_profile import ProfileRenderOutput
from server.transport import mcp, mcp_primer
from tests.unit._mcp_request import handle_request
from tests.unit.ch_fake import RecordingCH
from tests.unit.principals import acting_as, principal

DEFAULTS = {"org": "o", "namespace": "ns", "agent": "bot"}
CALLER = principal(org="o", namespaces=("ns",), subject="sa:reader")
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


async def _profile(toolset: str = "core") -> str:
    with acting_as(CALLER):
        return await mcp_primer._profile_section(CALLER, DEFAULTS, toolset=toolset)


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
