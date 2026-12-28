"""`loom code backfill` embeds with the fake embedder only under `--allow-fake-embedder`,
whichever flag asks for the vectors: `--embed` embeds each file as it indexes, and
`--phase embed` fills the stored stubs. The fake's vectors rank by character overlap, so
both spellings refuse and exit 2 before the run embeds anything, each with the remedy
that works for it: the embed phase fills only the stubs indexed under the embedder that
is set."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import code_backfill
from server.embedding.fake import FakeNGramEmbedder
from tests.unit.test_cli_backfill_second_pass import _PATHS, _backfill, _harness

_SPELLINGS = pytest.mark.parametrize(
    "spelling", [{"embed": True}, {"phase": "embed"}], ids=["embed-flag", "embed-phase"]
)

_REFUSED = (
    "refusing to backfill with the fake embedder 'fake-ngram-8': the vectors would be "
    "unusable. Set LOOM_EMBEDDING_MODEL to a real embedder (local, or a hosted model with "
    "its key)"
)
# What each spelling prints after the shared start.
_REMEDY = {
    "embed": " or pass --allow-fake-embedder for a dev run.\n",
    "phase": (
        "; the embed phase fills only the stubs indexed under the embedder that is set, so "
        "index again with --embed if the index was built under the fake one. Or pass "
        "--allow-fake-embedder for a dev run.\n"
    ),
}


def _world(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, embedder: Any
) -> tuple[dict[str, Any], list[tuple[str, str]]]:
    """A backfill on a stubbed store and checkout that embeds with `embedder`: the
    harness's plan, whose `batches` are the index batches that ran, and the embed phases
    that started."""
    _store, plan = _harness(monkeypatch, tmp_path, _PATHS)
    phases: list[tuple[str, str]] = []

    async def embed_phase(_repo: Any, org: str, ns: str, _args: Any) -> int:
        phases.append((org, ns))
        return 0

    monkeypatch.setattr(code_backfill, "_backfill_embed", embed_phase)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    return plan, phases


@_SPELLINGS
def test_a_backfill_refuses_to_embed_with_the_fake_embedder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    spelling: dict[str, Any],
) -> None:
    """Fails while `--phase embed` starts the embed phase without asking
    `_fake_embedder_refusal`: it exits 0 with the stubs embedded by the fake."""
    plan, phases = _world(monkeypatch, tmp_path, FakeNGramEmbedder(dim=8))
    assert _backfill(**spelling) == 2
    assert capsys.readouterr().err == _REFUSED + _REMEDY[next(iter(spelling))]
    assert plan["batches"] == []
    assert phases == []


@_SPELLINGS
def test_allow_fake_embedder_lets_either_spelling_embed_with_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    capsys: pytest.CaptureFixture[str],
    spelling: dict[str, Any],
) -> None:
    plan, phases = _world(monkeypatch, tmp_path, FakeNGramEmbedder(dim=8))
    assert _backfill(allow_fake_embedder=True, **spelling) == 0
    assert "refusing" not in capsys.readouterr().err
    if spelling.get("phase") == "embed":
        assert phases == [("acme", "code-x")]
        assert plan["batches"] == []
    else:
        assert phases == []
        assert len(plan["batches"]) == 4


def test_the_embed_phase_runs_on_a_real_embedder_without_the_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    _plan, phases = _world(monkeypatch, tmp_path, SimpleNamespace(model_name="m"))
    assert _backfill(phase="embed") == 0
    assert phases == [("acme", "code-x")]
    assert "refusing" not in capsys.readouterr().err
