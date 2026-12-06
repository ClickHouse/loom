"""A fake code repository and a `code.edit_context` runner over it, shared by the
edit-context unit tests."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from server.observability import degradations
from server.settings import settings


def code_plane_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn the code plane on, under org `o` and namespace `n`."""
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")


def edit_row(symbol_id: str, qualified_name: str, path: str, tier: str = "treesitter") -> dict:
    return {
        "symbol_id": symbol_id,
        "qualified_name": qualified_name,
        "name": qualified_name.rsplit("::", 1)[-1],
        "signature": f"def {qualified_name.rsplit('::', 1)[-1]}(self)",
        "path": path,
        "start_line": 10,
        "end_line": 20,
        "tier": tier,
        "kind": "method",
    }


GET_IN_X = edit_row("get-x", "pkg.a.x::Reader::get", "pkg/a/x.py")


class EditRepo:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.lookups: list[str] = []
        self.bodies: list[str] = []
        self.file_reads: list[str] = []

    async def symbols_by_name(self, org, ns, name, *, limit=50, path=""):
        self.lookups.append(name)
        bare = name.replace(".", "::").rsplit("::", 1)[-1]
        return [r for r in self.rows if r["name"] == bare and path in ("", r["path"])]

    async def functions_for_paths(self, org, ns, paths, **_kw):
        self.file_reads.extend(paths)
        return [r for r in self.rows if r["path"] in paths]

    async def file_rows_for_paths(self, org, ns, paths):
        return {p: {} for p in paths if any(r["path"] == p for r in self.rows)}

    async def paths_by_suffix(self, org, ns, suffixes, **_kw):
        return {s: [r["path"] for r in self.rows if r["path"].endswith(f"/{s}")] for s in suffixes}

    async def symbols_fuzzy(self, org, ns, needle, **_kw):
        return []

    async def outline_for_path(self, org, ns, path):
        return []

    async def grep_chunks(self, org, ns, pattern, **_kw):
        return []

    async def test_map_for(self, org, ns, paths, **_kw):
        return []

    async def all_state(self, org, ns):
        return {}


def run_edit_context(repo: EditRepo, after: Any = None, **fields: Any) -> Any:
    """`code.edit_context` over `repo`; `after()` runs in the same loop once it answers."""
    from server.code.api.models_symbol import CodeEditContextInput
    from server.code.app.symbol import outline
    from server.code.app.symbol import symbol as h

    async def body(r, org, ns, sym):
        repo.bodies.append(sym["symbol_id"])
        return f"<body {sym['symbol_id']}>"

    async def go():
        degradations.begin()
        with (
            patch.object(h, "CodeRepo", return_value=repo),
            patch.object(h, "symbol_body", new=body),
            patch.object(outline, "symbol_body", new=body),
            patch.object(h, "schedule_code_trace", new=lambda **k: None),
        ):
            out = await h.handle_code_edit_context(
                CodeEditContextInput(include_lessons=False, include_related_source=False, **fields)
            )
        if after is not None:
            await asyncio.sleep(0)
            after()
        return out

    return asyncio.run(go())
