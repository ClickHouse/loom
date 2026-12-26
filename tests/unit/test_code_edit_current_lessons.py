"""A compact edit can use reviewed guidance at the target's file revision."""

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.api.models_read import CodeReadWindow
from server.code.app import enrich
from server.code.domain.units import estimate_json_tokens
from server.core.hashing import sha256_value
from server.memory.domain.definitions import DEFINITION_KEY_PREFIX
from server.memory.domain.use_guidance import guidance_for_row
from server.settings import settings
from tests.unit.code_edit_fakes import EditRepo, code_plane_on, edit_row, run_edit_context

COMMIT = "a" * 40
ROW = dict(edit_row("f", "Cart::checkout", "src/cart.py", end_line=10), indexed_commit="b" * 40)


def _note(key: str, *, status: str = "active", **facts: Any) -> dict[str, Any]:
    sha = sha256_value(key)
    row = dict(
        status=status,
        requires_review=False,
        source_class="asserted",
        content_sha256=sha,
        verified_sha256=sha,
        verified_by="human:reviewer",
    )
    guidance = guidance_for_row(row, code_state="fresh", source_state="not_applicable", **facts)
    return dict(
        namespace="n",
        memory_key=key,
        excerpt=key,
        code_state="fresh",
        use_guidance=guidance.model_dump(),
    )


def _setup(
    monkeypatch: pytest.MonkeyPatch, notes: list[dict[str, Any]] | None, *, verified: bool = True
) -> AsyncMock:
    code_plane_on(monkeypatch)
    monkeypatch.setattr(settings, "code_enrich_timeout_s", 30)
    monkeypatch.setattr(settings, "code_result_lessons_tokens", 0)

    async def verify(repo: Any, org: str, ns: str, spans: list[Any]) -> None:
        if verified:
            spans[0].status = "complete"
            spans[0].indexed_commit = COMMIT
            spans[0].windows = [CodeReadWindow(start_line=10, end_line=10, text="<body f>")]

    monkeypatch.setattr("server.code.app.read.fill_verified_ranges", verify)
    read = AsyncMock(return_value=notes)
    monkeypatch.setattr(enrich, "lessons_for_symbol", read)
    return read


@pytest.mark.parametrize("mode", [{"token_budget": 2000}, {"source_mode": "local_read"}])
@pytest.mark.parametrize(
    "old",
    [
        _note("superseded", status="superseded"),
        _note("disputed", dispute="unresolved"),
        _note("prior", upstream_state="changed"),
        _note("undecided", stage="undecided"),
        _note("dependency") | {"dependencies_changed_more": 1},
        _note("mismatch") | {"code_state": "changed"},
        _note("unresolved definition") | {"memory_key": DEFINITION_KEY_PREFIX + "term"},
        {
            "memory_key": "unchecked",
            "excerpt": "verify first",
            "namespace": "n",
            "code_state": "fresh",
        },
    ],
)
def test_compact_edit_only_spends_on_current_lessons(
    monkeypatch: pytest.MonkeyPatch, mode: dict[str, Any], old: dict[str, Any]
) -> None:
    read = _setup(monkeypatch, [old, _note("reviewed")])
    out = run_edit_context(EditRepo([ROW]), name="src/cart.py:10", include_lessons=True, **mode)
    assert [n["memory_key"] for n in out.definitions[0].lessons] == ["reviewed"]
    read.assert_awaited_once()
    assert read.await_args is not None
    assert read.await_args.kwargs["fresh_at_commit"] == COMMIT
    assert read.await_args.kwargs["paths"] == ["src/cart.py"]
    assert read.await_args.kwargs["symbol_name"] == "Cart::checkout"
    assert out.tokens_returned == estimate_json_tokens(out.model_dump(mode="json"))


def test_unverified_edit_skips_memory_ordinary_read_keeps_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = _setup(monkeypatch, [_note("old", status="superseded")], verified=False)
    out = run_edit_context(
        EditRepo([ROW]), name="src/cart.py:10", include_lessons=True, token_budget=2000
    )
    assert not out.definitions[0].lessons
    read.assert_not_awaited()
    full = run_edit_context(EditRepo([ROW]), name="src/cart.py:10", include_lessons=True)
    assert full.definitions[0].lessons[0]["memory_key"] == "old"


def test_edit_lesson_deadline_is_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    read = _setup(monkeypatch, None)
    out = run_edit_context(
        EditRepo([ROW]), name="src/cart.py:10", include_lessons=True, token_budget=2000
    )
    assert out.definitions[0].lessons_unread
    read.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["read_timeout", "no_time_left", "empty", "superseded", "verified"]
)
async def test_compact_caller_distinguishes_unread_from_empty(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    import time

    from server.code.api.models_symbol import CodeEditContextInput
    from server.code.app.symbol.edit_lessons import attach_current_lessons
    from server.code.domain.units import CodeUnit

    via = dict(
        path="src/app.py", symbol="App.start", context={"commit": COMMIT, "text": "cart.checkout()"}
    )
    unit = CodeUnit(
        path="src/cart.py",
        symbol="Cart.checkout",
        examples=[{"evidence": "indirect_call", "via": via}],
    )
    read = _setup(monkeypatch, [])

    async def notes(*args: Any, symbol_name: str, **kwargs: Any) -> list[dict[str, Any]] | None:
        if symbol_name == unit.symbol:
            if case == "no_time_left":
                monkeypatch.setattr(settings, "code_enrich_timeout_s", 0)
            return []
        assert symbol_name == "App.start"
        if case == "read_timeout":
            return None
        if case == "empty":
            return []
        return [_note("caller", status="superseded" if case == "superseded" else "active")]

    read.side_effect = notes
    await attach_current_lessons(
        CodeEditContextInput(include_lessons=True), "o", "n", unit, COMMIT, started=time.monotonic()
    )
    assert unit.lessons_unread is (case in {"no_time_left", "read_timeout"})
    assert read.await_count == (1 if case == "no_time_left" else 2)
    assert [row["memory_key"] for row in unit.lessons] == (["caller"] if case == "verified" else [])
